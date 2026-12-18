'use strict';
const fs = require('node:fs'), path = require('node:path'), vm = require('node:vm'), { spawnNodeSync } = require('../_support/spawn_node.cjs');
const { compile } = require('../../scripts/workbench/compile.cjs');

// Exercise the shipped components, including their real Button/ErrorBox children.
// 契约体在 gantt_current_runtime 子进程里按源码执行，命令会话替身用该运行时挂出的 h.commandStub。
async function contract(h, assert, sourceData) {
  const { commandStub } = h;
  const w = h.runtime, idle = commandStub({
    phase: 'idle', locked: false, error: null, result: null, clearOutcome() {}, runRefresh: fn => fn(),
  });
  w.ReactDOM = { createPortal: element => element };
  w.localStorage = h.memoryStorage();
  w.fetch = () => { throw new Error('Unexpected network request'); };
  // 试调查看偏好的存储键不对外导出：契约经界面真实改一次偏好，再从本机存储的写入记录里认出落下的键。
  const keysWrittenSince = mark => [...new Set(w.localStorage.writes.slice(mark).filter(([kind]) => kind === 'set').map(([, key]) => key))];
  const prefKeyWrittenSince = mark => {
    const keys = keysWrittenSince(mark);
    assert.strictEqual(keys.length, 1, '一次查看偏好修改只写一把偏好键：' + JSON.stringify(keys));
    return keys[0];
  };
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
  // settlement 是宿主的写后读结算（useWriteSettlement）：这里还没有确收回执，结算停在待命态。
  const idleSettlement = { loading: false, done: false, error: null, retry() {}, dismiss: () => true };
  const CreateFormHost = props => w.React.createElement(ResourceForms, { ...props, basis: createBasis.useWriteBasis(props.command.ledger, createRead), readLatest: async () => createRead, settlement: idleSettlement });
  once(h.render(CreateFormHost, { kind: 'material', action: 'create', command: staleCreate }), '当前资料已变化，请先点「刷新最新资料」核对后再保存。', 1);
  once(h.render(SystemMaintenanceControls.Confirm, { action: 'create', reason: '当前操作不可用，请先刷新。' }), '当前操作不可用，请先刷新。', 1);

  const adoptionScope = { scenario_ref: h.reference(40), draft_ref: h.reference(41), task_count: 3,
    baseline: { plan_ref: h.reference(42), version: 1 } }, adoptionCalls = { inspect: 0, submit: 0, lookup: 0 };
  const adoptionSession = { saved: null, result: null, preview: null, disabled: false,
    storageError: null, error: null, notice: '', busy: false, editLocked: false, original: adoptionScope,
    draft: { reason: '核对完整安排', declared_operator: '经办人' }, close() {}, change() {}, finish() {}, sync() {},
    inspect() { adoptionCalls.inspect++; }, submit() { adoptionCalls.submit++; }, lookup() { adoptionCalls.lookup++; } };
  const officialIdentity = { kind: 'official', plan_ref: adoptionScope.baseline.plan_ref, version: 1, display_name: '正式采用方案' };
  const candidateIdentity = { kind: 'candidate', candidate_ref: h.reference(50), display_name: '候选方案 1', completeness: 'complete' };
  const adoptionDialog = (patch, extraProps = {}) => h.render(TrialAdoptionControls.Dialog,
    { session: { ...adoptionSession, ...patch }, baseIdentity: officialIdentity, name: '已保存试调', tasks: [], unplannedOperations: [], closedOutOperations: [], ...extraProps });
  const adoptionButton = (tree, label) => h.walk(tree).find(node => node.type === 'button' && visible(node) === label);
  const uncheckedAdoption = adoptionDialog({});
  once(uncheckedAdoption, '当前采用条件尚未完成预检。');
  assert(visible(uncheckedAdoption).includes('建草稿时的正式计划') && !visible(uncheckedAdoption).includes('批次影响对比来源'), '未预检态保持建草稿时的正式计划且不显示对比来源');
  assert(adoptionButton(uncheckedAdoption, '确认正式采用').props.disabled, 'Saving a scenario alone must not authorize adoption');
  const allowedAdoption = adoptionDialog({ preview: { ...adoptionScope, impact_summary: { red: 1, orange: 1, yellow: 0, green: 2, neutral: 1 }, validation: { can_adopt: true, issues: [] } } });
  once(allowedAdoption, '本次采用预检已通过，核对经办人后即可确认采用。');
  const allowedAdoptionText = visible(allowedAdoption);
  assert(allowedAdoptionText.includes('这次预检核对的正式计划') && allowedAdoptionText.includes('批次影响对比来源') && allowedAdoptionText.includes('正式采用方案 · v1'), 'R2-A2: 正式计划根已存方案采用预检展示对比来源并独立保留核对正式计划: ' + allowedAdoptionText);
  assert(allowedAdoptionText.includes('新增超期 1 批') && allowedAdoptionText.includes('超期加剧 1 批') && allowedAdoptionText.includes('顺延或换设备 0 批') && allowedAdoptionText.includes('无变化或提前 2 批') && allowedAdoptionText.includes('不可比或待排齐 1 批'), 'A6: 已存方案采用预检返回 impact_summary 时展示五档汇总条: ' + allowedAdoptionText);
  const candAllowedAdoption = adoptionDialog(
    { preview: { ...adoptionScope, impact_summary: { red: 0, orange: 0, yellow: 0, green: 3, neutral: 0 }, validation: { can_adopt: true, issues: [] } } },
    { baseIdentity: candidateIdentity },
  );
  const candAllowedText = visible(candAllowedAdoption);
  assert(candAllowedText.includes('这次预检核对的正式计划') && candAllowedText.includes('第 1 版') && candAllowedText.includes('批次影响对比来源') && candAllowedText.includes('排产候选《候选方案 1》') && candAllowedText.includes('无变化或提前 3 批'), 'R2-A2: 候选根已存方案采用预检明确标明排产候选对比来源: ' + candAllowedText);
  const candResultAdoption = adoptionDialog(
    {
      committedPreview: { ...adoptionScope, impact_summary: { red: 0, orange: 0, yellow: 0, green: 3, neutral: 0 }, validation: { can_adopt: true, issues: [] } },
      committedInput: { reason: '', declared_operator: '经办人' },
      result: { receipt_ref: 'r'.repeat(32), data: { official_plan: { plan_ref: h.reference(51), version: 2 }, row_count: 3 } },
    },
    { baseIdentity: candidateIdentity },
  );
  const candResultText = visible(candResultAdoption);
  assert(candResultText.includes('这次预检核对的正式计划') && candResultText.includes('批次影响对比来源') && candResultText.includes('排产候选《候选方案 1》') && candResultText.includes('无变化或提前 3 批'), 'R2-A2: 候选根已存方案采用确收结果态保留排产候选对比来源: ' + candResultText);
  const confirmAdoption = adoptionButton(allowedAdoption, '确认正式采用');
  assert(!confirmAdoption.props.disabled && !confirmAdoption.props['aria-disabled']);
  confirmAdoption.props.onClick({ currentTarget: {}, preventDefault() {} });
  assert.strictEqual(adoptionCalls.submit, 1, 'The existing confirmation callback remains the sole submit action');
  const rejectedAdoption = adoptionDialog({ preview: { scenario_ref: adoptionScope.scenario_ref,
    validation: { can_adopt: false, issues: [{ code: 'source_changed', message: '现场资料已变化。' }] } } });
  once(rejectedAdoption, '本次采用预检未通过，请按提示处理后重新预检。');
  assert(visible(rejectedAdoption).includes('建草稿时的正式计划') && !visible(rejectedAdoption).includes('批次影响对比来源'), 'R2-A2: 预检失败态保留建草稿时的正式计划标签且不显示对比来源');
  assert(adoptionButton(rejectedAdoption, '确认正式采用').props.disabled);
  adoptionButton(rejectedAdoption, '重新预检').props.onClick({ currentTarget: {}, preventDefault() {} });
  assert.strictEqual(adoptionCalls.inspect, 1);
  // R9 MINOR 3 + P6 A10 前端：采用预检弹窗按 task_ref / related_task_ref / closed_out_operations 的 operation_ref 展示具体工序身份，无对象时按批次或全局展示。
  const anchorTaskRef = h.reference(43), relatedTaskRef = h.reference(44), closedOutOpRef = h.reference(47);
  const anchorBlockedDialog = h.render(TrialAdoptionControls.Dialog, {
    session: { ...adoptionSession, preview: { scenario_ref: adoptionScope.scenario_ref, validation: { can_adopt: false, issues: [
      { code: 'scenario_execution_anchor_outdated', task_ref: anchorTaskRef, message: '这道工序的实绩报工已变化，原锚已失效。' },
      { code: 'precedence_violation', task_ref: anchorTaskRef, related_task_ref: relatedTaskRef, message: '后序开工早于前序完工。' },
      { code: 'closed_out_conflict', operation_ref: closedOutOpRef, batch_id: 'B-CLS', message: '已结案无槽工序存在约束冲突。' },
      { code: 'snapshot_stale', message: '当前计划已更新，请重新建稿。' },
    ] } } },
    name: '已保存试调',
    tasks: [
      { task_ref: anchorTaskRef, row_ref: anchorTaskRef, operation_ref: h.reference(48), original: { row_ref: h.reference(45) }, batch_id: 'B-101', sequence: 20, process_label: '精车', piece_id: 'A' },
      { task_ref: relatedTaskRef, row_ref: relatedTaskRef, operation_ref: h.reference(49), original: { row_ref: h.reference(46) }, batch_id: 'B-101', sequence: 10, process_label: '粗车', piece_id: null },
    ],
    unplannedOperations: [],
    closedOutOperations: [
      { operation_ref: closedOutOpRef, batch_id: 'B-CLS', sequence: 40, process_label: '热处理', piece_id: 'P3' },
    ],
  });
  const anchorBlockedText = visible(anchorBlockedDialog);
  assert(anchorBlockedText.includes('B-101 · 20 精车（分件 A）') && anchorBlockedText.includes('这道工序的实绩报工已变化，原锚已失效。'), anchorBlockedText);
  assert(anchorBlockedText.includes('后序开工早于前序完工。') && anchorBlockedText.includes('关联：B-101 · 10 粗车') && anchorBlockedText.includes('当前计划已更新，请重新建稿。'), anchorBlockedText);
  assert(anchorBlockedText.includes('B-CLS · 40 热处理（分件 P3）') && !anchorBlockedText.includes('批次 B-CLS'), 'A10: 已结案无槽工序应解析准确工序标题而非退化成批次 B-CLS: ' + anchorBlockedText);
  // B6 T2-6：黄灯预检（status="warning", can_adopt=true）保持可确认，并列出黄灯提示行。
  const warningAdoption = h.render(TrialAdoptionControls.Dialog, {
    session: { ...adoptionSession, preview: { ...adoptionScope, validation: { status: 'warning', can_adopt: true, issues: [
      { code: 'hold_window_override', severity: 'warning', task_ref: anchorTaskRef, message: '这道工序被调进了来源排产的不重排时段，请确认现场能接上。' },
    ] } } },
    name: '已保存试调',
    tasks: [{ task_ref: anchorTaskRef, row_ref: anchorTaskRef, operation_ref: h.reference(48), original: { row_ref: h.reference(45) }, batch_id: 'B-101', sequence: 20, process_label: '精车', piece_id: 'A' }],
    unplannedOperations: [],
    closedOutOperations: [],
  });
  const warningText = visible(warningAdoption);
  assert(warningText.includes('包含不重排时段调整提示') && warningText.includes('这道工序被调进了来源排产的不重排时段'), warningText);
  assert(!adoptionButton(warningAdoption, '确认正式采用').props.disabled, 'Warning preview must keep confirm button enabled');
  // B6 T3-5：保存并采用弹窗渲染方案名称与影响账单统计，提交不带 confirm。
  const TrialAdoptionAPI = h.module('TrialAdoptionAPI.js');
  assert.deepStrictEqual(JSON.parse(JSON.stringify(TrialAdoptionAPI.saveAndAdoptInput({ name: ' 新方案 ', reason: ' ', declared_operator: ' 王工 ' }))), { name: '新方案', declared_operator: '王工' });
  assert.throws(() => TrialAdoptionAPI.saveAndAdoptInput({ name: '  ', reason: '', declared_operator: '王工' }), err => err.fields.some(f => f.path === 'name'));
  const saveAdoptDialog = h.render(TrialAdoptionControls.Dialog, {
    session: { ...adoptionSession, saveAndAdopt: true, original: { draft_ref: adoptionScope.draft_ref, revision: 1, task_count: 3, baseline: adoptionScope.baseline },
      draft: { name: '方案甲', reason: '', declared_operator: '王工' },
      preview: { draft_ref: adoptionScope.draft_ref, task_count: 3, baseline: adoptionScope.baseline,
        impact_summary: { red: 1, orange: 0, yellow: 1, green: 2, neutral: 0 },
        validation: { status: 'valid', can_adopt: true, issues: [] } } },
    baseIdentity: candidateIdentity, name: '', tasks: [], unplannedOperations: [], closedOutOperations: [],
  });
  const saveAdoptText = visible(saveAdoptDialog);
  assert(saveAdoptText.includes('试调方案名称') && saveAdoptText.includes('这次预检核对的正式计划') && saveAdoptText.includes('批次影响对比来源') && saveAdoptText.includes('排产候选《候选方案 1》') && saveAdoptText.includes('新增超期 1 批') && adoptionButton(saveAdoptDialog, '确认保存并采用'), saveAdoptText);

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

    // 3) R7-A5：视角切换与筛选重置经 apply 原子提交；日期倒置拦截时视角按钮、类型/状态下拉集合与后续查询均留在原视角，不发生半提交撕裂。
    const backupQueries = [];
    h.serve({
      'GET /api/workbench/v1/system/backups': call => {
        backupQueries.push({ record_kind: call.query.record_kind || '', start: call.query.start || '', end: call.query.end || '', type: call.query.type || '' });
        return h.route.envelope({ ...maintenance, capabilities: { create: true, delete: true, restore: true, blocked_reason: '', restore_reason: '' }, rows: [firstFile], page: { number: 1, size: 10, total: 1, pages: 1 } }, sameSnapshot);
      },
    });
    const atomicBk = h.mount(SystemMaintenanceRecords, { ...recordProps, kind: 'backups', initialContext: defaultRecordContexts.backups });
    let abTree = await atomicBk.settle();
    const selectValues = (tree, label) => {
      const sel = h.walk(tree).find(node => node.type === 'select' && node.props['aria-label'] === label);
      return h.walk(sel).filter(node => node.type === 'option').map(opt => opt.props.value);
    };
    const allTypeOptions = selectValues(abTree, '记录类型');
    const allStatusOptions = selectValues(abTree, '记录状态');
    assert(allTypeOptions.includes('manual') && allTypeOptions.includes('backup_create'), '全部视角初始包含备份文件与维护事件类型');
    assert(allStatusOptions.includes('unverified') && allStatusOptions.includes('partial'), '全部视角初始包含备份文件与维护事件状态');
    assert.strictEqual(button(abTree, '全部').props['aria-pressed'], true);
    assert.strictEqual(button(abTree, '维护事件').props['aria-pressed'], false);
    const queryCountBefore = backupQueries.length;

    dateInput(abTree, '开始日期').props.onChange({ target: { value: '2026-10-12' } });
    abTree = atomicBk.update();
    dateInput(abTree, '结束日期').props.onChange({ target: { value: '2026-10-10' } });
    abTree = atomicBk.update();
    click(button(abTree, '维护事件'));
    abTree = atomicBk.update();
    once(abTree, '开始日期不能晚于结束日期。');
    assert.strictEqual(backupQueries.length, queryCountBefore, '日期倒置拦截时不发读取请求');
    assert.strictEqual(button(abTree, '全部').props['aria-pressed'], true, '拦截后视角按钮高亮留在全部');
    assert.strictEqual(button(abTree, '维护事件').props['aria-pressed'], false, '拦截后维护事件按钮不高亮');
    assert.deepStrictEqual(selectValues(abTree, '记录类型'), allTypeOptions, '拦截后记录类型下拉选项保持全部视角');
    assert.deepStrictEqual(selectValues(abTree, '记录状态'), allStatusOptions, '拦截后记录状态下拉选项保持全部视角');

    // 修正日期后点「查询」，仍在「全部」视角查询，不会隐式跳到「维护事件」。
    dateInput(abTree, '结束日期').props.onChange({ target: { value: '2026-10-13' } });
    abTree = atomicBk.update();
    filterForm(abTree).props.onSubmit({ preventDefault() {} });
    abTree = await atomicBk.settle();
    assert.strictEqual(backupQueries.length, queryCountBefore + 1);
    assert.deepStrictEqual(backupQueries[backupQueries.length - 1], { record_kind: '', start: '2026-10-12', end: '2026-10-13', type: '' });
    assert.strictEqual(button(abTree, '全部').props['aria-pressed'], true);

    // 合法日期下切「维护事件」原子同步视角与下拉选项，再点「清除筛选」原子重置。
    click(button(abTree, '维护事件'));
    abTree = await atomicBk.settle();
    assert.strictEqual(backupQueries[backupQueries.length - 1].record_kind, 'maintenance_event');
    assert.strictEqual(button(abTree, '维护事件').props['aria-pressed'], true);
    assert(!selectValues(abTree, '记录类型').includes('manual') && selectValues(abTree, '记录类型').includes('backup_create'));
    const resetBtn = h.walk(abTree).find(node => node.type === 'button' && node.props['aria-label'] === '清除筛选');
    click(resetBtn);
    abTree = await atomicBk.settle();
    assert.deepStrictEqual(backupQueries[backupQueries.length - 1], { record_kind: '', start: '', end: '', type: '' });
    assert.strictEqual(button(abTree, '全部').props['aria-pressed'], true);
    assert.deepStrictEqual(selectValues(abTree, '记录类型'), allTypeOptions);
    atomicBk.unmount();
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
  const stoppedOp = { job_ref: stoppedJobRef, action: 'restore', state: 'succeeded', state_label: '已完成', terminal: true, code: 'restored',
    message: '数据库已恢复完成，请关闭并重启软件。', filename: 'backup.db', protection_filename: 'before.db',
    database_origin: 'selected_backup', action_origin: '来自所选备份', audit_persisted: true, updated_at: '2026-10-10T08:05:00',
    history: [{ state: 'succeeded', time: '2026-10-10T08:05:00', label: '已完成' }],
    source_verification: { target: 'verified', protection: 'verified', sqlite_integrity: 'passed' },
    source_facts: [{ label: '所选备份文件', value: '文件信息未变' }, { label: '保护副本文件', value: '文件信息未变' }, { label: '数据库完整性检查', value: '完整性检查通过' }] };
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
  const calibrationMethod = { version: 'v1', min_samples: 5, max_samples: 20, rule_summary: '取最近 20 条来源与版本已确认的整道完工记录，至少 5 条才生成中位数建议。原定额为 0 或未填写时都不算相对偏差。' };
  const suggestion = { template_operation_ref: selectedRecord, part_no: 'P-01', sequence: 10, operation_label: '车削', old_unit_hours: 1, suggested_unit_hours: null,
    sample_count: 0, candidate_count: 0, sample_refs: [], exclusion_reasons: [], blocked_reasons: [] };
  h.serve({ 'GET /api/workbench/v1/calibration': () => h.route.envelope({
      summary: { total: 1, over_20_percent: 0, suggested: 0, insufficient_data: 1 }, items: [], page: { number: 1, size: 20, pages: 1, total: 1 },
      source_constraints: [], exports: { formats: ['csv', 'xlsx'] }, checked_suggestion: { suggestion_ref: selectedRecord, in_scope: true } }, calibrationAsOf),
    'GET /api/workbench/v1/calibration/export': () => h.route.json(h.route.failure('snapshot_stale', stale), 409),
    'GET /api/workbench/v1/calibration/*': () => h.route.envelope({ method: calibrationMethod, suggestion, samples: [] }, calibrationAsOf) });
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
    lineage_evidence_ref: null, sample_revision: 's'.repeat(32), confirmed_finish: null, completed_quantity: 2,
    unknown_record_count: 0, effective_processing_hours: 2, unit_hours: 1, exclusion_reasons: [], data_gaps: [], reports: [calibrationReport] };
  const calibrationTree = h.render(CalibrationDetail, { selected: selectedRecord, sampleRef: calibrationSample.sample_ref, onSample() {}, onClose() {}, onRefresh() {},
    result: { data: { method: calibrationMethod, suggestion, samples: [calibrationSample] } } });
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
  // hrs-2：校准详情里的外协样本（processing_hours_applicable: false）四处均显示“不适用”，不写未知或未填写。
  const extCalReport = {
    report_ref: h.reference(21), report_no: 'RG-EXT-01', source: 'manual',
    recorded_against_plan_ref: h.reference(22), recorded_against_task_ref: h.reference(23),
    actual_start: '2026-10-09T08:00:00', actual_end: '2026-10-09T10:00:00', completed_quantity: 10,
    effective_processing_hours: null, processing_hours_applicable: false,
    actual_machine_ref: null, actual_operator_ref: null, remark: '外协回厂', recorded_at: '2026-10-09T10:05:00',
    revision_ref: h.reference(24), local_operator: '张三', declared_operator: '李四', revision_count: 2,
    correction_history: [
      { revision_ref: h.reference(23), previous_revision_ref: null, action: 'create', before: null, reason: null, local_operator: '张三', declared_operator: '李四',
        recorded_at: '2026-10-09T10:05:00', receipt_ref: 'e'.repeat(32),
        after: { actual_start: '2026-10-09T08:00:00', actual_end: '2026-10-09T10:00:00', completed_quantity: 10, effective_processing_hours: null,
          actual_machine_ref: null, actual_operator_ref: null, remark: '初录' } },
      { revision_ref: h.reference(24), previous_revision_ref: h.reference(23), action: 'correct', reason: '补充说明', local_operator: '张三', declared_operator: '李四',
        recorded_at: '2026-10-09T10:20:00', receipt_ref: 'f'.repeat(32),
        before: { actual_start: '2026-10-09T08:00:00', actual_end: '2026-10-09T10:00:00', completed_quantity: 10, effective_processing_hours: null,
          actual_machine_ref: null, actual_operator_ref: null, remark: '初录' },
        after: { actual_start: '2026-10-09T08:00:00', actual_end: '2026-10-09T10:00:00', completed_quantity: 10, effective_processing_hours: null,
          actual_machine_ref: null, actual_operator_ref: null, remark: '外协回厂' } },
    ],
  };
  const extCalSample = {
    sample_ref: h.reference(20), selected: false, template_operation_ref: h.reference(1), template_revision: 1,
    batch_code: 'B-EXT', operation_code: 'OP-20', lineage_evidence_ref: h.reference(25),
    sample_revision: 'x'.repeat(32), confirmed_finish: '2026-10-09T10:00:00', completed_quantity: 10, unknown_record_count: 0,
    effective_processing_hours: null, unit_hours: null, processing_hours_applicable: false,
    exclusion_reasons: [{ code: 'processing_basis_unconfirmed', message: '尚未确认该工序按自制逐次报工核算加工工时。' }],
    data_gaps: [], reports: [extCalReport],
  };
  const extCalTree = h.render(CalibrationDetail, { selected: selectedRecord, sampleRef: extCalSample.sample_ref, onSample() {}, onClose() {}, onRefresh() {},
    result: { data: { method: calibrationMethod, suggestion, samples: [extCalSample] } } });
  const extSampleSummary = h.walk(extCalTree).filter(n => n.type === 'summary').map(h.text).find(t => t.includes('B-EXT'));
  assert(extSampleSummary.includes('工时不适用') && !extSampleSummary.includes('工时未知'), extSampleSummary);
  assert(h.text(extCalTree).includes('单件工时：不适用；数量未知记录 0 条。'), h.text(extCalTree));
  const extReportSummary = h.walk(extCalTree).filter(n => n.type === 'summary').map(h.text).find(t => t.startsWith('报工 · '));
  assert(extReportSummary.includes('工时 不适用') && !extReportSummary.includes('工时 未填写'), extReportSummary);
  const extReportRefs = h.walk(extCalTree).filter(n => n.type === 'dl' && n.props.className === 'ca-refs')
    .map(dl => h.walk(dl.children).filter(c => c.type === 'dt' || c.type === 'dd').map(h.text)).find(cells => cells[0] === '实际开工');
  assert.strictEqual(extReportRefs[extReportRefs.indexOf('有效加工工时（小时）') + 1], '不适用', JSON.stringify(extReportRefs));
  const extRevisionRows = h.walk(extCalTree).filter(n => n.type === 'table' && n.props['aria-label'] === '更正前后值')
    .map(table => h.walk(table).filter(n => n.type === 'tr' && h.walk(n.children).some(c => c.type === 'td'))
      .map(tr => h.walk(tr.children).filter(c => c.type === 'th' || c.type === 'td').map(h.text)));
  assert.deepEqual(extRevisionRows[0].find(r => r[0] === '有效加工工时（小时）'), ['有效加工工时（小时）', '新增，无原值', '不适用']);
  assert.deepEqual(extRevisionRows[1].find(r => r[0] === '有效加工工时（小时）'), ['有效加工工时（小时）', '不适用', '不适用']);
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
    active: { critical: new Set(), related: new Set(), target: null }, onSelect() {}, onHover() {}, onChainTarget() {}, onOverlap() {}, onFocusMark() {}, onStep() {}, patch() {} });
  const ganttBar = h.walk(ganttTree).find(n => n.type === 'button' && n.props['data-actual-mark'] === 'actual');
  const ganttFace = h.walk(ganttBar).filter(n => n.type === 'span').map(h.text);
  assert(ganttFace.includes('未填写 · 1.50 小时') && !ganttFace.some(text => text.includes('未知')), JSON.stringify(ganttFace));
  // 实际甘特按批次分泳道时打印稿看不到每道工序由谁执行：打印态工序行（含剩余安排行）标签多一行计划执行主体，外协写这一版冻结的
  // 外协供应商，自制写计划设备 / 人员，行高随之加一行说明；屏幕态与按设备、人员分泳道的打印稿不加。
  {
    const AGModel = h.module('ActualGanttModel.js');
    const printMachine = h.reference(13), printOperator = h.reference(14), internalRef = h.reference(15), externalRef = h.reference(16);
    const printItem = (ref, task) => ({ ...ganttItem, task: { ...ganttItem.task, task_ref: ref, supplier_label: null, machine_ref: null, operator_ref: null, ...task } });
    const internalItem = printItem(internalRef, { source: 'internal', machine_ref: printMachine, operator_ref: printOperator });
    const externalItem = printItem(externalRef, { source: 'external', supplier_label: '精密外协厂' });
    const template = (item, kind, height) => ({ key: 'B-01:' + item.task.task_ref + ':' + kind, kind, height, item, reports: [], baseline: kind === 'actual',
      track: 1, trackCount: 1, planEnd: ganttEnd, marks: [] });
    const printPrepared = mode => ({ mode, labels: new Map([[printMachine, 'M1 · 车床'], [printOperator, 'O1 · 张三']]), taskIndex: new Map(), dataRange: null,
      latestReport: null, counts: {}, items: [], shownRefs: new Set(), start: ganttStart, end: ganttEnd, asOf: ganttEnd,
      groups: [{ id: 'B-01', label: 'B-01', reportCount: 0, hours: { known: null, unknown: 0 }, members: new Map([[internalRef, { rows: [template(internalItem, 'actual', 88)] }],
        [externalRef, { rows: [template(externalItem, 'remaining', 64)] }]]) }] });
    const laneRows = model => model.rows.filter(row => row.kind !== 'group').map(row => [row.height, row.executor]);
    assert.deepEqual(laneRows(AGModel.layoutPrepared(printPrepared('batch'), {}, { printing: false })), [[88, undefined], [64, undefined]], '屏幕态工序行不加执行主体');
    assert.deepEqual(laneRows(AGModel.layoutPrepared(printPrepared('machine'), {}, { printing: true })), [[88, undefined], [64, undefined]], '按设备分泳道的打印稿不加执行主体');
    const printedModel = AGModel.layoutPrepared(printPrepared('batch'), {}, { printing: true });
    assert.deepEqual(laneRows(printedModel), [[106, '计划资源：M1 · 车床 / O1 · 张三'], [82, '外协供应商：精密外协厂']], JSON.stringify(laneRows(printedModel)));
    const printedTree = h.render(h.module('ActualGanttRows.jsx').ActualGanttRows, { model: printedModel, printing: true,
      view: { mode: 'batch', collapsed: {}, selected: null }, width: 400, viewport: 400, left: 0, top: 0, height: 400, labelWidth: 240, dense: false,
      active: { critical: new Set(), related: new Set(), target: null }, onSelect() {}, onHover() {}, onChainTarget() {}, onOverlap() {}, onFocusMark() {}, onStep() {}, patch() {} });
    assert.deepEqual(h.walk(printedTree).filter(n => n.props && n.props['data-actual-print-executor']).map(h.text), ['计划资源：M1 · 车床 / O1 · 张三', '外协供应商：精密外协厂'],
      '批次模式打印稿的工序行标签写出计划执行主体');

    // 设备、人员视图：外协工序不占本厂设备与人员，归入「外协供应商」泳道（分组 'external'），泳道名只差具体是哪家。这条泳道的工序行
    // （含剩余安排行）写这一版冻结的供应商名，没记供应商写「未指定外协供应商」：屏幕上写进行标题按钮的悬浮说明、行高不变；
    // 打印稿是标签里的可见说明，行高加一行（18px）。同一视图的自制设备 / 人员泳道不加。外协泳道在屏幕上按用户展开后的状态渲染。
    const laneItem = (ref, task) => ({ ...printItem(ref, task), execution: { ...ganttItem.execution, execution_state: 'unreported', reports: [] } });
    const ownLaneItem = laneItem(internalRef, { source: 'internal', machine_ref: printMachine, operator_ref: printOperator });
    const namedLaneItem = laneItem(externalRef, { source: 'external', supplier_label: '精密外协厂' });
    const unnamedLaneItem = laneItem(h.reference(17), { source: 'external', supplier_label: null });
    const laneFacts = AGModel.prepare({
      resources: [{ kind: 'machine', ref: printMachine, business_code: 'M1', label: '车床' }, { kind: 'operator', ref: printOperator, business_code: 'O1', label: '张三' }],
      axis_span: { start: '2026-10-09T08:00:00', end: '2026-10-09T10:00:00' }, items: [ownLaneItem, namedLaneItem, unnamedLaneItem],
    }, '2026-10-09T10:00:00');
    const laneView = { query: '', late: 'all', feedback: 'all', onlySelected: false, selected: null }, expandedExternal = { external: false };
    const laneModel = (mode, printing) => AGModel.layoutPrepared(AGModel.selectPrepared(AGModel.groupPrepared(laneFacts, mode), laneView), expandedExternal, { printing });
    const laneShape = model => model.rows.map(row => row.kind === 'group' ? row.group.id : [row.kind, row.height, row.executor]);
    for (const [mode, ownLane] of [['machine', printMachine], ['operator', printOperator]]) {
      assert.deepEqual(laneShape(laneModel(mode, false)), [ownLane, ['actual', 88, undefined], ['remaining', 64, undefined],
        'external', ['actual', 88, '精密外协厂'], ['remaining', 64, '精密外协厂'], ['actual', 88, '未指定外协供应商'], ['remaining', 64, '未指定外协供应商']],
      mode + ' 视图屏幕态：外协泳道的工序行写冻结的供应商名、行高不变，自制泳道不加');
      assert.deepEqual(laneShape(laneModel(mode, true)), [ownLane, ['actual', 88, undefined], ['remaining', 64, undefined],
        'external', ['actual', 106, '精密外协厂'], ['remaining', 82, '精密外协厂'], ['actual', 106, '未指定外协供应商'], ['remaining', 82, '未指定外协供应商']],
      mode + ' 视图打印稿：外协泳道的工序行加高一行说明，自制泳道行高不变');
    }
    const renderLanes = printing => h.render(h.module('ActualGanttRows.jsx').ActualGanttRows, { model: laneModel('machine', printing), printing,
      view: { mode: 'machine', collapsed: expandedExternal, selected: null }, width: 400, viewport: 400, left: 0, top: 0, height: 1000, labelWidth: 240, dense: false,
      active: { critical: new Set(), related: new Set(), target: null }, onSelect() {}, onHover() {}, onChainTarget() {}, onOverlap() {}, onFocusMark() {}, onStep() {}, patch() {} });
    const taskRows = tree => h.walk(tree).filter(n => n.type === 'div' && n.props['data-task-row']);
    const rowTitle = row => h.walk(row).find(n => n.type === 'button' && n.props.className === 'fg-task-select').props.title;
    const printCaption = row => h.walk(row).filter(n => n.props && n.props['data-actual-print-executor']).map(h.text);
    const own = AGModel.taskLabel(ownLaneItem.task), named = AGModel.taskLabel(namedLaneItem.task), unnamed = AGModel.taskLabel(unnamedLaneItem.task);
    const screenLanes = taskRows(renderLanes(false));
    assert.deepEqual(screenLanes.map(rowTitle), [own, own, named + '\n精密外协厂', named + '\n精密外协厂', unnamed + '\n未指定外协供应商', unnamed + '\n未指定外协供应商'],
      '屏幕态外协泳道的行标题悬浮写出冻结的供应商名，自制泳道只写工序');
    assert.deepEqual(screenLanes.map(printCaption), [[], [], [], [], [], []], '屏幕态不加可见的执行主体说明');
    assert.deepEqual(screenLanes.map(row => row.props.style.height), [88, 64, 88, 64, 88, 64], '屏幕态行高不变');
    const printedLanes = taskRows(renderLanes(true));
    assert.deepEqual(printedLanes.map(printCaption), [[], [], ['精密外协厂'], ['精密外协厂'], ['未指定外协供应商'], ['未指定外协供应商']],
      '打印稿外协泳道的工序行标签写出冻结的供应商名，自制泳道不加');
    assert.deepEqual(printedLanes.map(row => row.props.style.minHeight), [88, 64, 106, 82, 106, 82], '打印稿外协泳道的工序行加高一行说明');
  }
  h.setStub('CalibrationAdoptionAction.jsx', undefined);

  // 定额校准采用确收后按这次回执刷新（与值班台同构）：列表带 check_suggestion_ref，由后端 checked_suggestion 权威结算所选模板的去留。
  // 列表与详情按后端的真实形状分页、出行：采用后模板升到第 2 版，原有 5 条完工记录都是第 1 版的（版本不符），同版本可用记录为 0，
  // 于是数据不足、没有建议与偏差，也不再超过 20%。
  // 1) 「仅看绝对偏差 > 20%」筛选下采用后：新列表 in_scope=false，宿主随新列表退选、收起详情，0 次详情读取；
  //    关窗后操作区只留一条成功提示，说明模板已不在当前筛选结果里，不报任何错误。
  // 2) 每页 1 条、所选模板排在第 2 页（第 1 页是另一道模板）但仍在筛选内：首屏与采用后都靠 in_scope=true 保留所选，
  //    并按最新列表的快照票重读一次详情，详情区显示新定额。
  // 3) 还没采用、模板就离开了筛选：「刷新所选模板」只停用编辑、不落页面；关窗后工具栏「预检采用」带原因禁用，点它也不再开窗。
  {
    const fixedCrypto = w.crypto;
    w.crypto = { getRandomValues: values => values.fill(0x5d) };
    const { unitHours } = h.module('CalibrationControls.jsx');
    const tplRef = h.reference(71), otherRef = h.reference(72), partRef = h.reference(73), leftScope = '这道模板工序已不在当前筛选结果里，详情已收起。';
    const snap = gen => ('C' + gen).padEnd(32, '0');
    const rowOf = (ref, partNo, sequence, adoptedRow) => ({
      suggestion_ref: ref, operation_ref: ref, template_operation_ref: ref, template_revision: adoptedRow ? 2 : 1, template_snapshot: 'v' + (adoptedRow ? 2 : 1) + '-' + ref.slice(-2),
      part_ref: partRef, part_no: partNo, part_name: '轴', sequence, operation_label: '车削', source: 'internal', old_unit_hours: adoptedRow ? 1.5 : 2,
      candidate_count: 5, sample_refs: [], sample_revisions: [], method_version: 'm1',
      ...(adoptedRow ? {
        suggested_unit_hours: null, sample_count: 0, eligible_sample_count: 0, excluded_count: 5,
        exclusion_reasons: [{ code: 'template_revision_mismatch', message: '来源模板的版本和当前版本不同，不能混用。', count: 5 }],
        deviation_percent: null, absolute_deviation_percent: null, over_20_percent: false, status: 'insufficient_data',
        blocked_reasons: [{ code: 'insufficient_samples', message: '这个模板版本下可用的完工记录不足 5 条，暂时不给建议值。' }],
      } : {
        suggested_unit_hours: 1.5, sample_count: 5, eligible_sample_count: 5, excluded_count: 0, exclusion_reasons: [],
        deviation_percent: -25, absolute_deviation_percent: 25, over_20_percent: true, status: 'suggested', blocked_reasons: [],
      }) });
    // 列表行不带只给详情的四项。
    const listRow = row => Object.fromEntries(Object.entries(row).filter(([key]) => !['sample_refs', 'sample_revisions', 'exclusion_reasons', 'template_snapshot'].includes(key)));
    // 后端替身：before 是按图号排在所选模板前面的其他模板；整份筛选结果分页，所选模板在筛选里就 in_scope=true，不论它在第几页。
    // moved 表示还没采用，模板已被别处改得离开了筛选。
    const serveCalibration = ({ scope, before }) => {
      const state = { adopted: false, moved: false, listGen: 1, detailReads: 0, detail404s: 0, previews: 0, seenChecks: [], listSnapshots: [], detailSnapshots: [] };
      const meta = () => ({ snapshot_ref: snap(state.listGen), as_of: '2026-10-10T08:0' + state.listGen + ':00' });
      const template = () => rowOf(tplRef, 'P-71', 10, state.adopted);
      const inFilter = () => !state.moved && (scope.deviation !== 'over_20_percent' || template().over_20_percent);
      const shell = { scope: { kind: 'calibration', ...scope }, method_version: 'm1', method: calibrationMethod, source_constraints: [], exports: { formats: ['csv', 'xlsx'] } };
      h.serve({
        'GET /api/workbench/v1/calibration': call => {
          const checkRef = call.query.check_suggestion_ref, number = Number(call.query.page), size = Number(call.query.size);
          const rows = before.concat(inFilter() ? [template()] : []);
          if (checkRef !== undefined) state.seenChecks.push(checkRef);
          state.listSnapshots.push(meta().snapshot_ref);
          return h.route.envelope({ ...shell,
            summary: { total: rows.length, over_20_percent: rows.filter(row => row.over_20_percent).length,
              suggested: rows.filter(row => row.status === 'suggested').length, insufficient_data: rows.filter(row => row.status === 'insufficient_data').length },
            items: rows.slice((number - 1) * size, number * size).map(listRow), page: { number, size, total: rows.length, pages: Math.max(1, Math.ceil(rows.length / size)) },
            ...(checkRef === undefined ? {} : { checked_suggestion: { suggestion_ref: checkRef, in_scope: rows.some(row => row.suggestion_ref === checkRef) } }),
          }, meta());
        },
        'GET /api/workbench/v1/calibration/*': call => {
          state.detailSnapshots.push(call.query.snapshot_ref);
          if (!inFilter()) { state.detail404s++; return h.route.json(h.route.failure('entity_not_found', '这条建议不在当前筛选结果里。数据可能已更新，请刷新后重新选择。'), 404); }
          state.detailReads++;
          return h.route.envelope({ ...shell, suggestion: { ...template(), generated_at: meta().as_of, ...meta() }, samples: [] }, meta());
        },
        'POST /api/workbench/v1/calibration/*/adopt-preview': () => {
          state.previews++;
          return h.route.envelope({
            template_operation_ref: tplRef, suggestion: template(), generated_at: '2026-10-10T08:01:00', effect_scope: 'future_template_use_only', samples: [],
            latest_adoption: null, validation: { status: 'valid', can_adopt: true, issues: [] },
            write_context: { write_token: 'w'.repeat(32), expires_at: null, capabilities: { 'calibration.adopt': true }, blocked_reasons: [] } }, { snapshot_ref: null });
        },
        'POST /api/workbench/v1/calibration/*/adopt': call => {
          state.adopted = true; state.listGen++;
          return { ok: true, result: 'committed', receipt_ref: 'a'.repeat(32), replayed: false, warnings: [], data: {
            adoption_ref: h.reference(74), template_operation_ref: tplRef, request_key: call.body.request_key, ...call.body.input, application_operator: 'local',
            adopted_at: '2026-10-10T08:02:00', old_unit_hours: 2, new_unit_hours: 1.5, template_revision_before: 1, template_revision_after: 2 } };
        },
      });
      return state;
    };
    const dialogs = tree => h.walk(tree).filter(node => node.props.role === 'dialog');
    // 打开工作区（记住的所选模板）并点「预检采用」开窗。
    const openAdoption = async ({ scope, table, before }) => {
      const state = serveCalibration({ scope, before });
      const board = h.mount(CalibrationWorkspace, { initialContext: { scope, table, selected: tplRef } });
      await board.settle();
      assert.deepStrictEqual(state.seenChecks, [tplRef], 'The first list read asks the backend whether the remembered template is in the filter');
      assert.strictEqual(state.detailReads, 1, 'A template still in the filter (even off the current page) has its detail read on the list ticket');
      click(button(board.tree, '预检采用'));
      await board.settle();
      assert.strictEqual(state.previews, 1, 'Opening the dialog previews the adoption once');
      return { state, board };
    };
    const calibrationCase = async options => {
      const { state, board } = await openAdoption(options);
      h.walk(board.tree).find(n => n.type === 'input' && n.props['aria-label'] === '经办人').props.onChange({ target: { value: '张工' } });
      board.update();
      click(button(board.tree, '确认采用'));
      await board.settle();
      const tree = await board.settle();
      assert.deepStrictEqual(state.seenChecks, [tplRef, tplRef], 'The receipt refresh asks the backend about the selected template again');
      assert.strictEqual(dialogs(tree).length, 0, 'The adoption dialog closes once its receipt refresh lands');
      assert.strictEqual(state.detail404s, 0, 'Backend checked_suggestion settles membership before any detail read, so no 404 is ever requested');
      assert(!h.walk(tree).some(node => node.props.role === 'alert'), 'No error flashes after the confirmed adoption');
      assert(visible(tree).includes('采用已完成。') && visible(tree).includes('以后仍可继续修订'), 'The action area keeps the confirmed adoption notice');
      return { tree, state, unmount: board.unmount };
    };
    const left = await calibrationCase({ scope: { deviation: 'over_20_percent' }, before: [] });
    assert.strictEqual(left.state.detailReads, 1, 'A template that left the filter is deselected with the new list, without a detail read');
    once(left.tree, leftScope);
    assert(!visible(left.tree).includes('完工记录与来源核对'), 'The detail of the deselected template is closed');
    left.unmount();
    const kept = await calibrationCase({ scope: {}, table: { page: 1, size: 1 }, before: [rowOf(otherRef, 'P-70', 20, false)] });
    assert.strictEqual(kept.state.detailReads, 2, 'A template still in the filter keeps its selection and rereads its detail once on the new snapshot');
    assert.deepStrictEqual(kept.state.listSnapshots, [snap(1), snap(2)], 'The receipt refresh reads a new list snapshot');
    assert.deepStrictEqual(kept.state.detailSnapshots, kept.state.listSnapshots, 'Each detail read carries the ticket of the list read just before it');
    assert(h.walk(kept.tree).some(n => n.type === 'tr' && visible(n).includes('P-70')) && !h.walk(kept.tree).some(n => n.type === 'tr' && visible(n).includes('P-71')),
      'Page 1 of the size-1 list shows only the other template; the selected one stays on page 2');
    const detailPanel = h.walk(kept.tree).find(n => n.type === 'aside' && /\bca-detail\b/.test(n.props.className));
    const detailFacts = Object.fromEntries(h.walk(detailPanel).filter(n => n.type === 'div' && Array.isArray(n.children) && n.children[0] && n.children[0].type === 'dt')
      .map(n => [h.text(n.children[0]), h.text(n.children[1])]));
    assert.strictEqual(detailFacts['原定额'], unitHours(1.5), 'The reread detail shows the adopted quota as the current one');
    assert.strictEqual(detailFacts['建议定额'], '暂无建议', 'After the revision bump no same-revision record is usable, so there is no suggestion yet');
    assert.strictEqual(detailFacts['可用记录数'], '0 条', 'The revision-1 records no longer count for revision 2');
    assert(!visible(kept.tree).includes(leftScope), 'The notice does not claim the template left the filter');
    kept.unmount();
    {
      const { state, board } = await openAdoption({ scope: { deviation: 'over_20_percent' }, before: [] });
      state.moved = true; state.listGen++;
      click(button(board.tree, '刷新所选模板'));
      let tree = await board.settle();
      assert(visible(tree).includes('当前所选工序模板不在筛选范围或已停用'), 'Leaving the filter before adoption only pauses editing in the dialog');
      assert.strictEqual(state.detailReads, 1, 'Leaving the filter reads no detail');
      click(button(tree, '关闭'));
      tree = await board.settle();
      assert.strictEqual(dialogs(tree).length, 0, 'The paused dialog closes directly');
      const launcher = button(tree, '预检采用');
      assert.strictEqual(launcher.props['data-wb-disabled-reason'], '所选模板已不在当前筛选结果里，请刷新列表后重新选择。', 'The toolbar says why it cannot reopen');
      assert(launcher.props['aria-disabled'] || launcher.props.disabled, 'The toolbar launcher is disabled once the template left the filter');
      click(launcher);
      tree = await board.settle();
      assert.strictEqual(dialogs(tree).length, 0, 'Clicking the disabled launcher opens no dialog');
      assert.strictEqual(state.previews, 1, 'and sends no preview that could never pass');
      board.unmount();
    }
    {
      // 工时定额校准搜索草稿单源归属（仅显式搜索提交）：未提交的搜索框草稿不会被概览卡片、来源/状态下拉或偏差复选框偷提交或冲掉；
      // 仅搜索表单提交才更新已提交 query，点击「清除筛选」同时清空草稿与全部筛选维度。
      const seenQueries = [];
      h.serve({
        'GET /api/workbench/v1/calibration': call => {
          seenQueries.push({
            query: call.query.query || '',
            source: call.query.source || null,
            status: call.query.status || 'all',
            deviation: call.query.deviation || 'all',
          });
          return h.route.envelope({
            scope: { kind: 'calibration', query: call.query.query || '', source: call.query.source || null, status: call.query.status || 'all', deviation: call.query.deviation || 'all' },
            method_version: 'm1', method: calibrationMethod, source_constraints: [], exports: { formats: ['csv', 'xlsx'] },
            summary: { total: 2, over_20_percent: 1, suggested: 1, collecting: 1, insufficient_data: 0 },
            items: [], page: { number: 1, size: 20, total: 0, pages: 1 },
          }, { snapshot_ref: snap(1), as_of: '2026-10-10T08:01:00' });
        },
      });
      const board = h.mount(CalibrationWorkspace, { initialContext: { scope: { query: 'OLD' } } });
      let tree = await board.settle();
      const searchInput = t => h.walk(t).find(n => n.type === 'input' && n.props['aria-label'] === '搜索校准明细');
      assert.strictEqual(searchInput(tree).props.value, 'OLD');
      assert.strictEqual(seenQueries.length, 1);
      assert.strictEqual(seenQueries[0].query, 'OLD');
      // 1) 编辑搜索框为未提交草稿 DRAFT，不发请求
      searchInput(tree).props.onChange({ target: { value: 'DRAFT' } });
      tree = board.update();
      assert.strictEqual(searchInput(tree).props.value, 'DRAFT');
      assert.strictEqual(seenQueries.length, 1, '编辑搜索草稿不自动触发请求');
      // 2) 点顶部概览卡片「已有建议」：沿用已提交 OLD，保留草稿 DRAFT
      click(h.walk(tree).find(n => n.type === 'button' && n.props['data-metric'] === 'suggested'));
      tree = await board.settle();
      assert.deepStrictEqual(seenQueries[seenQueries.length - 1], { query: 'OLD', source: null, status: 'suggested', deviation: 'all' });
      assert.strictEqual(searchInput(tree).props.value, 'DRAFT', '点击概览卡片后未提交草稿不丢失');
      // 3) 切工序来源下拉：沿用已提交 OLD，保留草稿 DRAFT
      h.walk(tree).find(n => n.type === 'select' && n.props['aria-label'] === '工序来源').props.onChange({ target: { value: 'internal' } });
      tree = await board.settle();
      assert.deepStrictEqual(seenQueries[seenQueries.length - 1], { query: 'OLD', source: 'internal', status: 'suggested', deviation: 'all' });
      assert.strictEqual(searchInput(tree).props.value, 'DRAFT', '切换来源下拉后未提交草稿不丢失且不被偷提交');
      // 4) 切建议状态下拉：沿用已提交 OLD，保留草稿 DRAFT
      h.walk(tree).find(n => n.type === 'select' && n.props['aria-label'] === '建议状态').props.onChange({ target: { value: 'collecting' } });
      tree = await board.settle();
      assert.deepStrictEqual(seenQueries[seenQueries.length - 1], { query: 'OLD', source: 'internal', status: 'collecting', deviation: 'all' });
      assert.strictEqual(searchInput(tree).props.value, 'DRAFT', '切换状态下拉后未提交草稿不丢失且不被偷提交');
      // 5) 勾选偏差复选框：沿用已提交 OLD，保留草稿 DRAFT
      h.walk(tree).find(n => n.type === 'input' && n.props.type === 'checkbox').props.onChange({ target: { checked: true } });
      tree = await board.settle();
      assert.deepStrictEqual(seenQueries[seenQueries.length - 1], { query: 'OLD', source: 'internal', status: 'collecting', deviation: 'over_20_percent' });
      assert.strictEqual(searchInput(tree).props.value, 'DRAFT', '勾选偏差复选框后未提交草稿不丢失且不被偷提交');
      // 6) 显式提交搜索表单：提交 DRAFT
      h.walk(tree).find(n => n.type === 'form' && n.props['aria-label'] === '校准筛选').props.onSubmit({ preventDefault() {} });
      tree = await board.settle();
      assert.deepStrictEqual(seenQueries[seenQueries.length - 1], { query: 'DRAFT', source: 'internal', status: 'collecting', deviation: 'over_20_percent' });
      assert.strictEqual(searchInput(tree).props.value, 'DRAFT');
      // 7) 再次编辑草稿后点「清除筛选」：清空草稿并复位全部筛选条件
      searchInput(tree).props.onChange({ target: { value: 'TEMP' } });
      tree = board.update();
      click(h.walk(tree).find(n => n.type === 'button' && n.props['aria-label'] === '清除筛选'));
      tree = await board.settle();
      assert.deepStrictEqual(seenQueries[seenQueries.length - 1], { query: '', source: null, status: 'all', deviation: 'all' });
      assert.strictEqual(searchInput(tree).props.value, '');
      board.unmount();
    }
    w.crypto = fixedCrypto;
  }

  // A committed:false 409 from the real ResourceCalendar host + CalendarDayDialog submit keeps a single visible stale notice and recovery action.
  const ResourceCalendar = h.module('ResourceCalendar.jsx').ResourceCalendar;
  w.crypto = { getRandomValues: values => { values.fill(1); return values; } };
  const dayPeriods = [{ start: '08:00', end: '16:00', day_offset: 0 }];
  const day = { date: '2026-10-10', day: 10, weekday: 5, is_weekend: true, is_today: false, explicit: false, calendar_ref: null, entity: null, default_periods: dayPeriods,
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
    Object.assign(categories.external, { kind: 'outsourcing_receipts', tracking_basis: 'manual_receipt_facts', unregistered_due_items: [],
      ...Object.fromEntries(['receipt_count', 'current_receipt_count', 'awaiting_return_count', 'overdue_count', 'returned_count',
        'awaiting_confirmation_count', 'unregistered_count', 'source_gap_count'].map(key => [key, 0])) });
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
  const item = { item_ref: h.reference(6), subject: '测试风险', handling, allowed_transitions: ['new', 'following'],
    transition_rules: { reopen: null, transitions: { new: { backward: false, required_fields: [] }, following: { backward: false, required_fields: ['owner', 'deadline', 'action'] } } },
    source: {}, risk: {}, write_context: { write_token: 'fixture', capabilities: { transition: true } } };
  const dashboardRejected = await rejection(DashboardSession.useCommand,
    command => command.submit(item, 'transition', { target_status: 'following', owner: '经办人', deadline: '2026-10-11', action: '核对', remark: '说明' }));
  assert.strictEqual(dashboardRejected.saved, null);
  // 处置弹窗从宿主按条目持有的读取取依据：这里用真实持有者包一层。
  const DashboardBasis = h.module('shared/session/write-basis.js'), dashboardRead = { data: { item } };
  const DashboardHandlingHost = props => w.React.createElement(DashboardHandling, { ...props, basis: DashboardBasis.useWriteBasis(props.command.ledger, dashboardRead), settlement: idleSettlement });
  const dashboardOutcome = h.render(DashboardHandlingHost, { command: dashboardRejected });
  once(dashboardOutcome, failure);

  const after = { sent: '2026-10-09T08:00:00', planned: '2026-10-11T08:00:00', returned: null, confirmedState: 'in_transit', returned_quantity: 0, last_arrival_at: null };
  const target = { kind: 'single', batch_ref: h.reference(7), supplier_ref: h.reference(8), operation_refs: [h.reference(9)], grouping_basis: 'explicit_receipt_membership',
    batch: { ref: h.reference(7), business_code: 'B1', label: '批次' }, supplier: { ref: h.reference(8), label: '供应商' }, operations: [{ operation_ref: h.reference(9), business_code: 'OP1', label: '工序' }] };
  const input = { sent: after.sent, planned: after.planned, confirmedState: after.confirmedState, target: OutsourcingContract.target(target), declared_operator: '经办人', reason: '登记说明' };
  const preview = { ok: true, schema_version: 1, warnings: [], meta: { request_ref: '1'.repeat(32), source: 'production', time_basis: 'factory_local', snapshot_ref: null, as_of: '2026-10-10T08:00:00' },
    data: { input, target, before: null, after, target_quantity: 10, remaining_quantity: 10, reason: input.reason, production_reports: [], outsourcing_ref: null, can_confirm: true,
      write_context: { write_token: 'fixture', capabilities: { confirm: true } } } };
  const outsourcingRejected = await rejection(() => APSResourceSession.useCommand(OutsourcingContract),
    command => command.submit('outsourcing', 'create', null, preview.data.write_context, preview.data.input));
  assert.strictEqual(outsourcingRejected.phase, 'rejected');
  const outsourcingOutcome = h.render(OutsourcingControls.Editor, { command: outsourcingRejected, memory: { open: () => '' }, settlement: idleSettlement });
  once(outsourcingOutcome, failure);
  assert(visible(outsourcingOutcome).includes('预检核对'), 'A rejected registration must return to the editable form');

  const currentItem = { ...item, category: 'delivery', risk: { active: true }, allowed_transitions: ['new', 'following'], navigation: [] };
  // MINOR-6 + MINOR-7：前端彻底删除 matchesScope 镜像，列表刷新带 check_item_ref 由后端权威返回 checked_item：
  // 1) 在 status='new'（待分析）筛选下将选中项改为 following（跟进中）并提交，宿主按这次回执自动刷新：
  //    新快照列表返回 checked_item.in_scope === false，在发详情请求前立即退选，零 404 请求且页面不闪报错；刷新成功即关窗并给处置结果提示。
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
    fieldByLabel(DashboardContract.labels.remark + '（选填）').props.onChange({ target: { value: '开始跟进处理' } }); filterBoard.update();
    click(button(filterBoard.tree, '提交处置'));
    await filterBoard.settle();
    const afterCompleteTree = await filterBoard.settle();
    assert(!button(afterCompleteTree, '完成'), 'The handling receipt has no separate finish button');
    assert.strictEqual(h.walk(afterCompleteTree).filter(node => node.props.role === 'dialog').length, 0, 'The handling dialog closes once its receipt refresh succeeds');
    assert(visible(afterCompleteTree).includes('处置已完成。'), 'The board reports the confirmed handling after closing the dialog');
    assert(seenCheckRefs.includes(currentItem.item_ref), 'Dashboard list refresh forwards check_item_ref for the selected item');
    assert.strictEqual(detail404s, 0, 'Backend checked_item.in_scope=false deselects before issuing any 404 detail query');
    assert(!visible(afterCompleteTree).includes('当前筛选下找不到这条记录。'), 'No stale 404 error flashes after completion');
    assert(!button(afterCompleteTree, '登记处置'), 'Detail panel is closed after automatic deselection');
    filterBoard.unmount();
    w.crypto = fixedCrypto;
  }
  // 2) 在 status='open'（未关闭）筛选下将选中项改为 following（仍属 open，且即使选中项已翻页不在第 1 页 items 中）：
  //    提交后宿主按回执自动刷新，后端 checked_item.in_scope === true 权威保留选中项，且点选列表行不触发额外列表重读。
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
    fieldByLabel(DashboardContract.labels.remark + '（选填）').props.onChange({ target: { value: '仍在未关闭范围内' } }); openBoard.update();
    click(button(openBoard.tree, '提交处置'));
    await openBoard.settle();
    const afterSyncTree = await openBoard.settle();
    const dialogs = tree => h.walk(tree).filter(node => node.props.role === 'dialog');
    assert.strictEqual(dialogs(afterSyncTree).length, 0, 'Dialog closes once the receipt refresh succeeds');
    assert(button(afterSyncTree, '登记处置'), 'Cross-page item with backend checked_item.in_scope=true stays selected after completion');
    assert.strictEqual(detailReads - readsBefore, 1, 'Retained selection reloads its updated detail on the new snapshot');
    assert(visible(afterSyncTree).includes('跟进中'), 'Updated detail reflects the new following status');
    // 点击列表中的另一条只刷新详情，不重拉列表。
    const listReadsBeforeClick = listReads;
    click(h.walk(afterSyncTree).find(node => node.type === 'button' && node.props['aria-label'] === '查看 ' + otherItem.subject + ' ' + DashboardContract.categories.delivery));
    await openBoard.settle();
    assert.strictEqual(listReads, listReadsBeforeClick, 'Clicking a row in the list does not re-fetch the dashboard list');
    openBoard.unmount();
    // 2b) 处置确收后宿主按这次回执刷新：列表读取失败时处置窗口保持已确认的回执与「刷新保存结果」，不关窗也不另给提示；
    //     点「刷新保存结果」只重读列表、不重发处置，读到后关窗并给出可关闭的处置结果提示。
    {
      let failList = false, transitions = 0;
      h.serve({
        'GET /api/workbench/v1/dashboard': call => {
          if (failList) { failList = false; return h.route.json(h.route.failure('storage_failure', '值班台列表暂时读不到。', { retryable: true }), 503); }
          listReads++; return makeOpenListResponse(call.query.check_item_ref || null);
        },
        'GET /api/workbench/v1/dashboard/items/*': () => {
          const snap = makeOpenListResponse(null);
          return { ...snap, data: { scope: scopeWire, as_of: snap.data.as_of, item: { ...currentItem, handling: { ...currentHandling } } } };
        },
        'POST /api/workbench/v1/dashboard/items/*/transition': call => {
          transitions++; currentHandling = nextHandling(call.body.input); listGen++;
          return { ok: true, result: 'committed', receipt_ref: 'f'.repeat(32), replayed: false, warnings: [],
            data: { item_ref: currentItem.item_ref, handling: currentHandling, source: {}, risk: currentItem.risk, history_ref: h.reference(17) } };
        },
      });
      const retryBoard = h.mount(WorkbenchDashboardWorkspace, {
        initialContext: { scope: { category: 'delivery', status: 'open' }, tab: 'items', item_ref: currentItem.item_ref },
      });
      await retryBoard.settle();
      click(button(retryBoard.tree, '登记处置')); retryBoard.update();
      const retryField = label => h.walk(retryBoard.tree).find(n => (n.type === 'select' || n.type === 'textarea' || n.type === 'input') && n.props['aria-label'] === label);
      retryField(DashboardContract.labels.action).props.onChange({ target: { value: '确认刷新失败也留住回执' } }); retryBoard.update();
      failList = true;
      click(button(retryBoard.tree, '提交处置'));
      await retryBoard.settle();
      const failedTree = await retryBoard.settle();
      const openDialogs = tree => h.walk(tree).filter(node => node.props.role === 'dialog');
      assert.strictEqual(transitions, 1);
      assert.strictEqual(openDialogs(failedTree).length, 1, 'A failed receipt refresh keeps the handling dialog open');
      assert(visible(failedTree).includes('值班台列表暂时读不到。'), 'The dialog shows the refresh failure');
      assert(visible(failedTree).includes('处置已完成。'), 'The dialog keeps the confirmed receipt');
      assert(!h.walk(failedTree).some(node => node.props['data-saved-notice']), 'No saved notice before the refresh succeeds');
      click(button(failedTree, '刷新保存结果'));
      const retriedTree = await retryBoard.settle();
      assert.strictEqual(transitions, 1, 'Refreshing the saved result does not resend the handling');
      assert.strictEqual(openDialogs(retriedTree).length, 0, 'The dialog closes once the retried refresh succeeds');
      const savedNote = h.walk(retriedTree).find(node => node.props['data-saved-notice']);
      assert(savedNote && visible(retriedTree).includes('处置已完成。'), 'The board shows the confirmed handling after closing the dialog');
      click(h.walk(savedNote).find(node => node.props['aria-label'] === '关闭处置结果提示'));
      assert(!h.walk(await retryBoard.settle()).some(node => node.props['data-saved-notice']), 'The handling notice can be dismissed');
      retryBoard.unmount();
    }
    // 2c) 值班台条目的外协入口去独立的“外协收发”视图：带上登记编号，并把离开时的值班台位置作为 return_to，回来时回到原条目。
    {
      const outsourcingRef = h.reference(31), calls = [];
      const outsourcingEntry = { view: 'outsourcing', context: { outsourcing_ref: outsourcingRef }, enabled: true, reason: null };
      h.serve({
        'GET /api/workbench/v1/dashboard': call => makeOpenListResponse(call.query.check_item_ref || null),
        'GET /api/workbench/v1/dashboard/items/*': () => {
          const snap = makeOpenListResponse(null);
          return { ...snap, data: { scope: scopeWire, as_of: snap.data.as_of, item: { ...currentItem, handling: { ...currentHandling }, navigation: [outsourcingEntry] } } };
        },
      });
      const navBoard = h.mount(WorkbenchDashboardWorkspace, {
        initialContext: { scope: { category: 'delivery', status: 'open' }, tab: 'items', item_ref: currentItem.item_ref },
        onNavigate: (view, context) => calls.push([view, context]),
      });
      const navTree = await navBoard.settle();
      click(button(navTree, '外协收发'));
      const afterNav = await navBoard.settle();
      assert.strictEqual(calls.length, 1, 'The outsourcing entry navigates to its own view');
      const [targetView, targetContext] = calls[0];
      assert.strictEqual(targetView, 'outsourcing');
      assert.strictEqual(targetContext.outsourcing_ref, outsourcingRef);
      assert.strictEqual(targetContext.return_to.view, 'dashboard');
      assert.strictEqual(targetContext.return_to.context.item_ref, currentItem.item_ref, 'Returning lands on the original handling item');
      assert.strictEqual(targetContext.return_to.context.tab, 'items');
      navBoard.unmount();
    }
    // 2d) 外协类别下值班台只留汇总和「去外协收发」，不再嵌一份外协登记页；跳转走条目跳转的同一个导航调用，
    //     return_to 是离开时的值班台位置，回来时还在外协类别。
    {
      const calls = [], base = dashboardFixture();
      Object.assign(base.data.categories.external, { receipt_count: 3, awaiting_return_count: 2 });
      const { input } = dashboardEnvelope(base, 'external');
      h.serve({ 'GET /api/workbench/v1/dashboard': () => input });
      const externalBoard = h.mount(WorkbenchDashboardWorkspace, {
        initialContext: { scope: { category: 'external' }, tab: 'items' },
        onNavigate: (view, context) => calls.push([view, context]),
      });
      const externalTree = await externalBoard.settle();
      const counts = Object.fromEntries(h.walk(externalTree).filter(node => node.props['data-external-count'])
        .map(node => [node.props['data-external-count'], visible(node)]));
      assert.strictEqual(counts.receipt_count, '3');
      assert.strictEqual(counts.awaiting_return_count, '2');
      assert(!h.walk(externalTree).some(node => node.props['data-outsourcing-workspace']), 'The board no longer nests an outsourcing page');
      click(button(externalTree, '去外协收发'));
      await externalBoard.settle();
      assert.strictEqual(calls.length, 1, 'The summary jumps to the outsourcing view');
      const [targetView, targetContext] = calls[0];
      assert.strictEqual(targetView, 'outsourcing');
      assert.deepEqual(Object.keys(targetContext), ['return_to'], 'The summary jump opens the registration list');
      assert.strictEqual(targetContext.return_to.view, 'dashboard');
      assert.strictEqual(targetContext.return_to.context.scope.category, 'external', 'Returning lands on the outsourcing category');
      externalBoard.unmount();
    }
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
  const picker = h.mount(OutsourcingControls.Editor, { command: picking, memory: { open: () => '' }, settlement: idleSettlement });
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

  // 可登记工序重读（刷新）期间：表体照画上一次读回的工序、表框标忙，行勾选、「打开已有登记」与翻页锁住，不叠读取空态；
  // 首读还没有展示值时才画读取空态；读回后放开。
  {
    const targetRow = (n, outsourcing_ref) => ({ operation_ref: h.reference(n), batch_ref: h.reference(960), supplier_ref: h.reference(961), sequence: n,
      label: '发黑', business_code: 'OP-' + n, piece: null, can_register: outsourcing_ref === null, outsourcing_ref,
      batch: { business_code: 'B-960', label: '轴' }, supplier: { label: '电镀厂' }, issues: [] });
    const pendingTargets = [];
    h.serve({ 'GET /api/workbench/v1/outsourcing/receipts': () => h.route.envelope(outsourcingPageOf([])),
      'GET /api/workbench/v1/outsourcing/targets': () => { const answer = h.route.deferred(); pendingTargets.push(answer); return answer.promise; } });
    const answerTargets = () => pendingTargets.shift().resolve(h.route.envelope(outsourcingPageOf([targetRow(962, null), targetRow(963, h.reference(964))]), { snapshot_ref: 'u'.repeat(32) }));
    const keptPicker = h.mount(OutsourcingControls.Editor, { command: picking, memory: { open: () => '' }, settlement: idleSettlement });
    const pickerView = tree => { const all = h.walk(tree), frame = all.find(node => typeof node.props.className === 'string' && node.props.className.includes('os-pick-scroll'));
      return { rows: frame ? all.filter(node => node.props['data-target-ref']).map(node => node.props['data-target-ref']) : null, busy: frame ? frame.props['aria-busy'] : null,
        choose: frame ? all.find(node => node.type === 'input' && node.props['aria-label'] === '选择工序 OP-962').props.disabled : null,
        open: frame ? button(tree, '打开已有登记').props.disabled : null,
        size: frame ? Boolean(all.find(node => node.type === 'select' && node.props['aria-label'] === '工序每页数量').props.disabled) : null,
        loading: visible(tree).includes('正在读取外协工序') }; };
    // 断言失败时也卸载：中止挂起的读取，让失败当场报出，不等传输层 30 秒超时。
    try {
      assert.deepStrictEqual(pickerView(await keptPicker.settle()), { rows: null, busy: null, choose: null, open: null, size: null, loading: true }, '首读还没有展示值：只画读取空态');
      answerTargets();
      const loadedRows = [h.reference(962), h.reference(963)];
      assert.deepStrictEqual(pickerView(await keptPicker.settle()), { rows: loadedRows, busy: undefined, choose: false, open: false, size: false, loading: false });
      click(h.walk(keptPicker.tree).find(node => node.type === 'button' && node.props['aria-label'] === '刷新可登记工序'));
      assert.deepStrictEqual(pickerView(await keptPicker.settle()), { rows: loadedRows, busy: true, choose: true, open: true, size: true, loading: false },
        '刷新期间照画上一次读回的工序并标忙，行勾选、打开已有登记与翻页锁住');
      answerTargets();
      assert.deepStrictEqual(pickerView(await keptPicker.settle()), { rows: loadedRows, busy: undefined, choose: false, open: false, size: false, loading: false }, '读回后放开');
    } finally { keptPicker.unmount(); }
  }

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
      const dialog = h.mount(OutOfScopeHost, { scope, command: cmd, onClose: () => { closedCount++; }, settlement: idleSettlement });
      await dialog.settle();
      const remarkField = () => h.walk(dialog.tree).find(n => n.type === 'textarea' && n.props['aria-label'] === DashboardContract.labels.remark + '（选填）');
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

  // Batch 4 R1 ui-1：补齐与更正采用最新修订时，只更新报工事实基线，保留开窗经办人与原因初值及当前编辑值；
  // 顺带：恢复已有草稿不白读 memory.open()。
  {
    const WorkbenchGuards = h.module('WorkbenchGuards.js');
    const WriteBasis = h.module('shared/session/write-basis.js');
    const seenPrompts = [];
    const unsubscribe = WorkbenchGuards.subscribe(prompt => { if (prompt) seenPrompts.push(prompt); });
    const prevStorage = w.localStorage;
    try {
      const storage = h.memoryStorage();
      storage.setItem('aps_workbench_handler_v1', '老王');
      w.localStorage = storage;
      const taskRef = h.reference(801), planRef = h.reference(802), opRef = h.reference(803), reportRef = h.reference(804);
      const makeTask = () => ({
        task_ref: taskRef, plan_ref: planRef, operation_ref: opRef, source: 'internal',
        execution: {
          execution_state: 'in_progress', closed_out_maintenance: false, known_completed_quantity: 5,
          target_quantity: 10, remaining_quantity: 5, unknown_record_count: 0, reports: [],
          write_context: { write_token: 'T'.repeat(32), capabilities: { create: true }, blocked_reasons: [] }
        }
      });
      const rec1 = {
        report_ref: reportRef, revision_ref: '1'.repeat(32), report_no: 'R-801',
        completed_quantity: 5, actual_start: '2026-10-20T08:00:00', actual_end: '2026-10-20T10:00:00',
        effective_processing_hours: 2, actual_machine_ref: null, actual_operator_ref: null, remark: null,
        write_context: { write_token: 'A'.repeat(32), capabilities: { supplement: true, correct: true }, blocked_reasons: [] }
      };
      const rec2 = {
        ...rec1, revision_ref: '2'.repeat(32), remark: '远端更新备注',
        write_context: { write_token: 'B'.repeat(32), capabilities: { supplement: true, correct: true }, blocked_reasons: [] }
      };
      const owner = 'field-ui1-guard';
      function GuardedFieldEditorHost({ read, task, record, action, command, onClosed, onLatestDraft }) {
        const [dirty, setDirty] = w.React.useState(false);
        const basis = WriteBasis.useWriteBasis(command.ledger, read);
        WorkbenchGuards.useDirtyGuard({ owner, dirty, message: '当前报工草稿尚未保存，确定放弃吗？' });
        const handleDraft = w.React.useCallback(state => { setDirty(state.dirty); onLatestDraft(state); }, [onLatestDraft]);
        const handleClose = w.React.useCallback(async () => {
          if (!await WorkbenchGuards.confirmLeave({ owner })) return;
          onClosed();
        }, [onClosed]);
        return w.React.createElement(FieldEditor, {
          task, record, action, basis, command, retained: null,
          onDraft: handleDraft, onRefresh() {}, onClose: handleClose
        });
      }
      for (const action of ['supplement', 'correct']) {
        for (const clearHandler of [false, true]) {
          seenPrompts.length = 0;
          let closed = 0, latestDraft = null;
          const cmd = commandStub({ phase: 'idle', busy: false, stale: false, unconfirmed: false, error: null, clearRejection() {} });
          const task = makeTask();
          const editor = h.mount(GuardedFieldEditorHost, {
            read: { data: { task } }, task, record: rec1, action, command: cmd,
            onClosed: () => { closed++; }, onLatestDraft: value => { latestDraft = value; }
          });
          h.walk(editor.tree).find(n => n.type === 'form').dom.scrollIntoView = () => {};
          await editor.settle();
          const handlerInput = () => h.walk(editor.tree).find(n => n.type === 'input' && n.props['aria-label'] === '经办人');
          assert.strictEqual(handlerInput().props.value, '老王', `${action}: 开窗预填本机经办人`);
          assert.strictEqual(latestDraft.dirty, false, `${action}: 预填本身不算未保存`);
          if (clearHandler) {
            handlerInput().props.onChange({ target: { value: '' } });
            await editor.settle();
            assert.strictEqual(latestDraft.dirty, true, `${action}: 主动清空经办人后应标脏`);
          }
          // 另一处更新报工记录到 rec2 -> 点击「采用最新记录继续编辑」
          editor.render({
            read: { data: { task: makeTask() } }, task: makeTask(), record: rec2, action, command: cmd,
            onClosed: () => { closed++; }, onLatestDraft: value => { latestDraft = value; }
          });
          await editor.settle();
          click(button(editor.tree, '采用最新记录继续编辑'));
          await editor.settle();
          assert.strictEqual(handlerInput().props.value, clearHandler ? '' : '老王', `${action}/${clearHandler}: 采用最新修订后保留当前经办人编辑值`);
          assert.strictEqual(latestDraft.initialDraft.declared_operator, '老王', `${action}/${clearHandler}: 采用最新修订后保留开窗经办人初值`);
          assert.strictEqual(latestDraft.initialDraft.remark, '远端更新备注', `${action}/${clearHandler}: 采用最新修订后报工事实基线更新到最新记录`);
          assert.strictEqual(latestDraft.dirty, clearHandler, `${action}/${clearHandler}: 采用最新修订后脏状态应与是否改动经办人一致`);
          // 点击取消：未改动经办人直接关闭不弹窗；主动清空经办人应弹出未保存提醒
          click(button(editor.tree, '取消'));
          await editor.settle();
          if (clearHandler) {
            assert.strictEqual(seenPrompts.length, 1, `${action}: 主动清空经办人并采用最新修订后，取消必须提醒未保存`);
            assert.strictEqual(closed, 0, `${action}: 未确认放弃前不关闭`);
            WorkbenchGuards.resolvePrompt(seenPrompts.at(-1).id, false);
            await editor.settle();
          } else {
            assert.strictEqual(seenPrompts.length, 0, `${action}: 预填不动并采用最新修订后，取消不应误报未保存`);
            assert.strictEqual(closed, 1, `${action}: 预填不动取消应直接关闭`);
          }
          editor.unmount();
        }
      }
      // 顺带：恢复已有草稿时不再白读 memory.open()。
      let storageReads = 0;
      const countingStorage = {
        getItem(key) { storageReads++; return storage.getItem(key); },
        setItem(key, value) { return storage.setItem(key, value); }
      };
      w.localStorage = countingStorage;
      h.setStub('FieldEditorFields.jsx', ({ first }) => w.React.createElement('input', { ref: first }));
      try {
        const task = makeTask();
        const savedDraft = { ...FieldContract.draft(rec1), declared_operator: '老王' };
        const retainedEntry = {
          baseline: { task_ref: task.task_ref, plan_ref: task.plan_ref, report_ref: rec1.report_ref, revision_ref: rec1.revision_ref, closed_out_maintenance: false },
          draft: savedDraft, initialDraft: savedDraft, suggestions: {}
        };
        const cmd = commandStub({ phase: 'idle', busy: false, stale: false, unconfirmed: false, error: null, clearRejection() {} });
        const RestoredHost = props => w.React.createElement(FieldEditor, { ...props, basis: WriteBasis.useWriteBasis(props.command.ledger, { data: { task } }) });
        const restored = h.mount(RestoredHost, {
          task, record: rec1, action: 'correct', command: cmd, retained: retainedEntry,
          onDraft() {}, onRefresh() {}, onClose() {}
        });
        h.walk(restored.tree).find(n => n.type === 'form').dom.scrollIntoView = () => {};
        await restored.settle();
        assert.strictEqual(storageReads, 0, '恢复已有草稿时不白读 memory.open()');
        restored.unmount();
      } finally {
        h.setStub('FieldEditorFields.jsx', undefined);
      }
    } finally {
      w.localStorage = prevStorage;
      unsubscribe();
    }
  }

  // Batch 4 R1 ui-2：外协页由唯一 selected 发布 outsourcing_ref 页面记忆（收起时省略该键）并保留原 return_to；
  // 覆盖：值班台进 A → 点 B → 恢复是 B；收起 → 恢复不重开；确收后自动定位 → 恢复是新登记；侧栏进入选 B → 恢复是 B。
  {
    const WorkbenchPageContext = h.module('WorkbenchPageContext.jsx');
    const refA = h.reference(901), refB = h.reference(902), refC = h.reference(903);
    const batchRef = h.reference(910), supplierRef = h.reference(911);
    const opA = h.reference(921), opB = h.reference(922), opC = h.reference(923);
    const mkTarget = (opRef, code) => ({
      kind: 'single', batch: { ref: batchRef, business_code: 'B-900', label: '轴' },
      supplier: { ref: supplierRef, label: '电镀厂' }, part: { business_code: 'P-900', label: '轴' },
      operations: [{ operation_ref: opRef, sequence: 10, label: '外协', business_code: code, piece: null }]
    });
    const mkReceipt = (ref, factNum, opRef, code) => ({
      outsourcing_ref: ref, latest_fact_ref: h.reference(factNum), target: mkTarget(opRef, code),
      sent: '2026-10-09T08:00:00', planned: '2026-10-12T08:00:00', returned: null,
      confirmedState: 'in_transit', returned_quantity: 0, last_arrival_at: null, target_quantity: 10, remaining_quantity: 10,
      state_label: '在途', overdue: false, awaiting_return: true, issues: [], can_preview: true, reported_quantities: { [opRef]: 0 }
    });
    const itemA = mkReceipt(refA, 931, opA, 'OP-A'), itemB = mkReceipt(refB, 932, opB, 'OP-B'), itemC = mkReceipt(refC, 933, opC, 'OP-C');
    const itemsByRef = { [refA]: itemA, [refB]: itemB };
    const listItems = [itemA, itemB];
    const pageMeta = items => ({ number: 1, size: 10, total: items.length, pages: 1 });
    const prevStorage = w.localStorage;
    const storage = h.memoryStorage();
    storage.setItem('aps_workbench_handler_v1', '李四');
    w.localStorage = storage;
    try {
      h.serve({
        'GET /api/workbench/v1/outsourcing/receipts': () => h.route.envelope(
          { items: listItems, page: pageMeta(listItems) },
          { as_of: '2026-10-10T09:00:00', snapshot_ref: 'S'.repeat(32) }
        ),
        'GET /api/workbench/v1/outsourcing/receipts/*/history': call => {
          const ref = call.path.split('/').at(-2);
          return h.route.envelope(
            { item: itemsByRef[ref], history: { items: [], page: pageMeta([]) } },
            { as_of: '2026-10-10T09:00:00', snapshot_ref: 'H'.repeat(32) }
          );
        },
        'GET /api/workbench/v1/outsourcing/targets': () => h.route.envelope({
          items: [{
            operation_ref: opC, batch_ref: batchRef, supplier_ref: supplierRef, sequence: 30,
            label: '发黑', business_code: 'OP-C', piece: null, can_register: true, outsourcing_ref: null,
            batch: { business_code: 'B-900', label: '轴' }, supplier: { label: '电镀厂' }, issues: []
          }],
          page: pageMeta([1])
        }, { as_of: '2026-10-10T09:00:00', snapshot_ref: 'T'.repeat(32) }),
        'POST /api/workbench/v1/outsourcing/receipts/preview': call => h.route.envelope({
          outsourcing_ref: null, target: itemC.target, before: null, after: itemC, target_quantity: 10, remaining_quantity: 10,
          reason: '外协发出登记', production_reports: [], input: call.body.input, can_confirm: true,
          write_context: { write_token: 'W'.repeat(32) }
        }, { as_of: '2026-10-10T09:00:00' }),
        'POST /api/workbench/v1/outsourcing/receipts': call => {
          itemsByRef[refC] = itemC;
          if (!listItems.includes(itemC)) listItems.push(itemC);
          return {
            ok: true, schema_version: 1, receipt_ref: 'e'.repeat(32), result: 'committed',
            data: { ...itemC, production_reports: [], declared_operator: call.body.input.declared_operator, reason: '外协发出登记', local_operator: 'u', confirmed_at: '2026-10-10T09:00:00' }
          };
        }
      });
      const remembered = [];
      const remember = ctx => remembered.push(JSON.parse(JSON.stringify(ctx)));
      const PageHost = ({ context }) => w.React.createElement(
        WorkbenchPageContext.Provider, { remember, scrollRestored: true, savedScroll: () => false, locateBoard: false, consumeLocateBoard() {} },
        w.React.createElement(OutsourcingWorkspace, { outsourcingRef: context.outsourcing_ref, returnTo: context.return_to })
      );
      const detailRef = tree => {
        const node = h.walk(tree).find(n => n.props && n.props['data-outsourcing-detail']);
        return node ? node.props['data-outsourcing-detail'] : null;
      };
      const dashboardReturn = { view: 'dashboard', context: { scope: { category: 'external' }, tab: 'items', item_ref: h.reference(990), history_page: 1 } };

      // 1. 值班台进 A → 点 B → 恢复是 B（保留 return_to）
      const visit1 = h.mount(PageHost, { context: { outsourcing_ref: refA, return_to: dashboardReturn } });
      await visit1.settle();
      assert.strictEqual(detailRef(visit1.tree), refA, '值班台进入先打开 A');
      assert(remembered.length > 0, '外协页挂载即通过页面记忆协议发布快照');
      assert.deepStrictEqual(remembered.at(-1), { outsourcing_ref: refA, return_to: dashboardReturn }, '首次进入发布 A 与原 return_to');
      click(h.walk(visit1.tree).find(n => n.type === 'button' && n.props['aria-label'] === '查看外协登记 OP-B'));
      await visit1.settle();
      assert.strictEqual(detailRef(visit1.tree), refB, '点击 B 切换到 B 详情');
      assert.deepStrictEqual(remembered.at(-1), { outsourcing_ref: refB, return_to: dashboardReturn }, '切选 B 后页面记忆更新为 B 且保留 return_to');
      const restoredContextB = remembered.at(-1);
      visit1.unmount();
      const visit2 = h.mount(PageHost, { context: restoredContextB });
      await visit2.settle();
      assert.strictEqual(detailRef(visit2.tree), refB, '按页面记忆恢复后仍是 B，不再回到 A');

      // 2. 收起 → 恢复不重开（省略 outsourcing_ref 键，保留 return_to）
      click(h.walk(visit2.tree).find(n => n.type === 'button' && n.props['aria-label'] === '收起外协详情'));
      await visit2.settle();
      assert.strictEqual(detailRef(visit2.tree), null, '收起后关闭详情面板');
      assert.strictEqual('outsourcing_ref' in remembered.at(-1), false, '收起时页面记忆必须省略 outsourcing_ref 键');
      assert.deepStrictEqual(remembered.at(-1), { return_to: dashboardReturn }, '收起后仍保留原 return_to');
      const restoredClosed = remembered.at(-1);
      visit2.unmount();
      const visit3 = h.mount(PageHost, { context: restoredClosed });
      await visit3.settle();
      assert.strictEqual(detailRef(visit3.tree), null, '收起后恢复不再重开原详情');
      visit3.unmount();

      // 3. 侧栏进列表 → 点 B → 恢复是 B（无 return_to 键）
      remembered.length = 0;
      const fromSidebar = h.mount(PageHost, { context: {} });
      await fromSidebar.settle();
      assert.deepStrictEqual(remembered.at(-1), {}, '侧栏空态进入发布空快照');
      click(h.walk(fromSidebar.tree).find(n => n.type === 'button' && n.props['aria-label'] === '查看外协登记 OP-B'));
      await fromSidebar.settle();
      assert.deepStrictEqual(remembered.at(-1), { outsourcing_ref: refB }, '侧栏进页再点 B 发布 outsourcing_ref 且不含 return_to');
      const sidebarSavedB = remembered.at(-1);
      fromSidebar.unmount();
      const restoredSidebarB = h.mount(PageHost, { context: sidebarSavedB });
      await restoredSidebarB.settle();
      assert.strictEqual(detailRef(restoredSidebarB.tree), refB, '侧栏切选 B 恢复后仍打开 B');
      restoredSidebarB.unmount();

      // 4. 确收后自动定位 → 恢复打开新登记 C
      remembered.length = 0;
      const createVisit = h.mount(PageHost, { context: {} });
      await createVisit.settle();
      click(button(createVisit.tree, '新增外协登记'));
      await createVisit.settle();
      const pickBox = h.walk(createVisit.tree).find(n => n.type === 'input' && n.props['aria-label'] === '选择工序 OP-C');
      pickBox.props.onChange({ target: { checked: true } });
      await createVisit.settle();
      const sentInput = h.walk(createVisit.tree).find(n => n.type === 'input' && n.props['aria-label'] === '实际发出');
      const plannedInput = h.walk(createVisit.tree).find(n => n.type === 'input' && n.props['aria-label'] === '计划回厂');
      sentInput.props.onChange({ target: { value: '2026-10-09T08:00:00' } });
      plannedInput.props.onChange({ target: { value: '2026-10-12T08:00:00' } });
      await createVisit.settle();
      click(button(createVisit.tree, '预检核对'));
      await createVisit.settle();
      click(button(createVisit.tree, '确认保存外协登记'));
      await createVisit.settle();
      assert.strictEqual(detailRef(createVisit.tree), refC, '确收后自动定位到新登记 C');
      assert.deepStrictEqual(remembered.at(-1), { outsourcing_ref: refC }, '确收自动定位通过唯一 selected 发布 C 到页面记忆');
      const savedAfterCommit = remembered.at(-1);
      createVisit.unmount();
      const restoredC = h.mount(PageHost, { context: savedAfterCommit });
      await restoredC.settle();
      assert.strictEqual(detailRef(restoredC.tree), refC, '确收后恢复页面仍打开新登记 C');
      restoredC.unmount();
    } finally {
      w.localStorage = prevStorage;
    }
  }

  // Batch 6 试调前端核心契约：甘特黄灯/冲突区分、资源按表过滤与顺延开关、目录一稿多案展开、保存停留在草稿与刷新/另起入口。
  {
    const TrialGantt = h.module('TrialGantt.jsx').TrialGantt;
    const TrialDetails = h.module('TrialDetails.jsx').TrialDetails;
    const TrialEditSession = h.module('TrialEditSession.js');
    // 单独挂工序详情时按页面同一条派生取草稿写入依据（TrialWorkspace 也用 useDraftWriteState 交给编辑会话）。
    const TrialDetailsWithSession = ({ basis, ...props }) => {
      const writeState = TrialEditSession.useDraftWriteState({ basis, data: props.data, commands: props.commands });
      const editSession = TrialEditSession.useTrialEditSession({ data: props.data, commands: props.commands, guardOwner: props.guardOwner, writeState });
      return w.React.createElement(TrialDetails, { ...props, editSession });
    };
    const TrialCatalog = h.module('TrialCatalog.jsx').TrialCatalog;
    const TrialWorkspaceSession = h.module('TrialWorkspace.jsx').TrialWorkspaceSession;
    const prevFetch = w.fetch;
    const prevResizeObserver = w.ResizeObserver;
    const prevInnerW = w.innerWidth, prevInnerH = w.innerHeight;
    w.ResizeObserver = class { observe() {} disconnect() {} };
    w.innerWidth = 1280; w.innerHeight = 800;
    try {
      const m1 = h.reference(101), m2 = h.reference(102), o1 = h.reference(103), o2 = h.reference(104), ot1 = h.reference(105);
      const tWarn = h.reference(106), tBlock = h.reference(107), b1 = h.reference(108), op1 = h.reference(109), op2 = h.reference(110), d1 = h.reference(111), p1 = h.reference(112), s1 = h.reference(113);
      const effortSide = { source: 'internal', quantity_basis: 'batch', target_quantity: 2, execution_quantity_basis: 'batch', execution_target_quantity: 2, remaining_quantity: 2,
        setup_standard_hours: 1, processing_standard_hours: 2, required_standard_hours: 3, setup_state: 'pending', requirement_role: 'new_schedule',
        external_cycle_days: null, external_group_id: null, external_merge_mode: null, effort_basis: 'runtime_requirement_v1', state: 'complete', allocation_state: 'new_schedule',
        data_gaps: [], evidence_source: { kind: 'trial', draft_ref: d1 },
        standard: { basis: 'archived_operation_standard', setup_standard_hours: 1, unit_standard_hours: 1, target_quantity: 2, remaining_quantity: 2, standard_total_hours: 3, state: 'complete', reason: null } };
      const defaultExec = {
        target_quantity: 2, known_completed_quantity: 0, remaining_quantity: 2,
        execution_state: 'not_started', data_quality: 'complete', target_basis: 'batch',
      };
      // 原安排号（original.row_ref）是来源侧的安排身份，与草稿自己的安排号不同；设备、人员名称取各自一侧记下的名称（C6）。
      const sourceRowOf = ref => 'e' + ref.slice(1);
      const mkTask = (ref, opRef, seq, issues, overrides = {}) => ({
        task_ref: ref, row_ref: ref, operation_ref: opRef, batch_ref: b1, source_task_ref: null, source_row_ref: sourceRowOf(ref),
        batch_id: 'B-6', sequence: seq, process_label: '车削', part_no: 'P-6', part_name: '零件六', piece_id: null, quantity: 2, batch_quantity: 2,
        priority: 'normal', due_date: '2026-10-20', due_state: 'specified', due_issue: null, source: 'internal', op_type_ref: ot1,
        machine_ref: m1, operator_ref: o1, machine_label: '合格车床', operator_label: '合格员工', start: '2026-10-10T08:00:00', end: '2026-10-10T11:00:00',
        original: { row_ref: sourceRowOf(ref), machine_ref: m1, operator_ref: o1, machine_label: '合格车床', operator_label: '合格员工', start: '2026-10-10T08:00:00', end: '2026-10-10T11:00:00' },
        hours: { setup_hours: 1, unit_hours: 1, total_hours: 3, basis: 'effective_processing_hours' },
        predecessor_refs: [], predecessor_operation_refs: [], issues, data_gaps: [], locked: false, changed: false, change_kind: 'unchanged', machine_change_pending: false,
        edit_context: { can_change: true, blocked_reasons: [] }, execution_anchor: null, execution_at_creation: defaultExec, execution: defaultExec,
        operation_effort: { before: effortSide, after: effortSide, counted_in_after: true, frozen_reason: null }, ...overrides,
      });
      const warnTask = mkTask(tWarn, op1, 10, [{ code: 'hold_window_override', severity: 'warning', task_ref: tWarn, message: '调动了不重排时段。' }], { machine_ref: m2, operator_ref: o2, machine_label: '不合资格车床', operator_label: '无授权员工', changed: true, change_kind: 'trial_edit' });
      const blockTask = mkTask(tBlock, op2, 20, [{ code: 'machine_overlap', severity: 'blocker', task_ref: tBlock, message: '设备冲突。' }]);
      const resources = {
        machines: [{ ref: m1, business_code: 'M1', label: '合格车床', status: 'active' }, { ref: m2, business_code: 'M2', label: '不合资格车床', status: 'active' }],
        operators: [{ ref: o1, business_code: 'O1', label: '合格员工', status: 'active' }, { ref: o2, business_code: 'O2', label: '无授权员工', status: 'active' }],
        authorizations: [{ machine_ref: m1, operator_ref: o1 }],
        machines_by_op_type: { [ot1]: [m1] },
        operators_by_op_type_machine: { [ot1]: { [m1]: [o1] } },
      };
      const ganttData = { draft_ref: d1, name: '', revision: 1, status: 'editing', scope: {}, task_count: 2, tasks: [warnTask, blockTask], resources,
        base: { plan_ref: p1 }, base_identity: { kind: 'official', plan_ref: p1, version: 1, display_name: '正式采用方案' },
        write_context: { write_token: 'T'.repeat(32), capabilities: { 'trial.change': true, 'trial.save': true, 'trial.discard': true }, blocked_reasons: [] } };
      // 1) TrialGantt：黄灯用 warning 类（不用 conflict），冲突用 conflict 类，图例含“调动了不重排时段”。
      const ganttTree = h.render(TrialGantt, { data: ganttData, selected: null, onInspect() {}, detailsOpen: false, onToggleDetails() {} });
      const warnBar = h.walk(ganttTree).find(n => n.type === 'button' && n.props['data-task-ref'] === tWarn);
      const blockBar = h.walk(ganttTree).find(n => n.type === 'button' && n.props['data-task-ref'] === tBlock);
      assert(warnBar.props.className.includes('warning') && !warnBar.props.className.includes('conflict'), warnBar.props.className);
      assert(blockBar.props.className.includes('conflict') && !blockBar.props.className.includes('warning'), blockBar.props.className);
      assert(visible(ganttTree).includes('调动了不重排时段'), visible(ganttTree));
      // 1b) TrialGantt 对照原安排：外协工序在试调里换了供应商，开着对照时按原侧冻结的旧供应商名也能搜到这道工序，关掉对照只搜当前侧；
      //     打印对照稿时工序标签写出原侧执行主体（原安排条只有悬浮提示，打印稿上看不到）。搜索词经来源范围 scope.query 进入搜索框。
      const supplierRef = h.reference(7101), supplierTask = mkTask(supplierRef, h.reference(7102), 30, [], {
        source: 'external', machine_ref: null, operator_ref: null, machine_label: null, operator_label: null, supplier_label: '新外协厂',
        changed: true, change_kind: 'trial_edit',
        original: { row_ref: sourceRowOf(supplierRef), machine_ref: null, operator_ref: null, machine_label: null, operator_label: null,
          supplier_label: '旧外协厂', start: '2026-10-10T08:00:00', end: '2026-10-10T11:00:00' } });
      const supplierData = { ...ganttData, draft_ref: h.reference(7103), scope: { query: '旧外协厂', resource_type: 'batch' }, task_count: 1, tasks: [supplierTask] };
      const supplierRow = tree => h.walk(tree).find(n => n.props && n.props['data-trial-task'] === supplierRef);
      const supplierMount = h.mount(TrialGantt, { data: supplierData, selected: null, onInspect() {}, detailsOpen: false, onToggleDetails() {} });
      await supplierMount.settle();
      assert(supplierRow(supplierMount.tree), '对照原安排开着时按原侧冻结的旧外协供应商名能搜到这道工序：' + visible(supplierMount.tree));
      const baselineLabel = h.walk(supplierMount.tree).find(n => n.type === 'label' && visible(n) === '对照原安排');
      const baselineBox = h.walk(baselineLabel).find(n => n.type === 'input' && n.props.type === 'checkbox');
      baselineBox.props.onChange({ target: { checked: false } });
      await supplierMount.settle();
      assert(!supplierRow(supplierMount.tree) && visible(supplierMount.tree).includes('当前显示范围没有匹配工序'), '关掉对照原安排后只搜当前侧，旧供应商名搜不到：' + visible(supplierMount.tree));
      supplierMount.unmount();
      let supplierPrintListener = null;
      const supplierMatchMedia = h.runtime.matchMedia;
      h.runtime.matchMedia = q => ({ media: String(q), matches: false, removeEventListener() {},
        addEventListener(type, fn) { if (String(q) === 'print' && type === 'change') supplierPrintListener = fn; } });
      const supplierPrint = h.mount(TrialGantt, { data: { ...supplierData, draft_ref: h.reference(7104), scope: { resource_type: 'batch' } }, selected: null, onInspect() {}, detailsOpen: false, onToggleDetails() {} });
      try {
        await supplierPrint.settle();
        assert(!h.walk(supplierPrint.tree).some(n => n.props && n.props['data-trial-print-original']), '屏幕态工序标签不重复原侧执行主体（悬浮提示已写）');
        supplierPrintListener({ matches: true });
        await supplierPrint.settle();
        const printedOriginal = h.walk(supplierPrint.tree).find(n => n.props && n.props['data-trial-print-original']);
        assert(printedOriginal && visible(printedOriginal) === '原安排：外协供应商：旧外协厂', '打印对照原安排时工序标签写出原侧冻结的外协供应商：' + visible(supplierPrint.tree));
        assert.deepStrictEqual(h.walk(supplierPrint.tree).filter(n => n.props && n.props['data-trial-print-current']).map(visible), ['外协供应商：新外协厂'],
          '打印时工序标签写出当前侧执行主体，不依赖条宽是否放得下条面文字');
        // 设备分组下换了设备的工序分成当前侧行与原资源行：打印时当前侧行只写当前执行主体，原资源行只写原安排，没换设备的行两条都写。
        const lanePrint = h.mount(TrialGantt, { data: { ...ganttData, draft_ref: h.reference(7105) }, selected: null, onInspect() {}, detailsOpen: false, onToggleDetails() {} });
        try {
          await lanePrint.settle();
          supplierPrintListener({ matches: true });
          await lanePrint.settle();
          const printRows = h.walk(lanePrint.tree).filter(n => n.props && n.props['data-trial-task'] !== undefined).map(row => {
            const lines = attr => h.walk(row).filter(n => n.props && n.props[attr]).map(visible);
            return [row.props['data-trial-task'], h.walk(row).some(n => n.props && n.props['data-trial-side'] === 'current') ? '当前侧行' : '原资源行',
              lines('data-trial-print-current'), lines('data-trial-print-original')];
          });
          assert.deepStrictEqual(printRows, [
            [tWarn, '原资源行', [], ['原安排：合格车床 / 合格员工']],
            [tBlock, '当前侧行', ['合格车床 / 合格员工'], ['原安排：合格车床 / 合格员工']],
            [tWarn, '当前侧行', ['不合资格车床 / 无授权员工'], []],
          ], '打印时执行主体按行角色输出：' + JSON.stringify(printRows));
        } finally {
          lanePrint.unmount();
        }
      } finally {
        supplierPrint.unmount();
        h.runtime.matchMedia = supplierMatchMedia;
      }
      // 2) TrialDetails：下拉按工种授权表过滤，不合规当前值保留并标“（不符合资格）”，顺延默认不勾选且提交必带 cascade_downstream。
      const sentChanges = [];
      let setSel = null;
      const detailProps = {
        data: ganttData,
        commands: { busy: false, blocked: false, unconfirmed: false, error: null, clearRejection() {}, execute: async (intent, tok) => { sentChanges.push({ intent, tok }); return true; }, replay: async () => true },
        basis: { usable: () => true }, onSelect() {}, onRecheck: async () => true,
        guardOwner: 'b6-detail', inspectFocus: { current: null }, onCollapse() {},
      };
      const DetailHost = () => {
        const [sel, setS] = w.React.useState(null);
        setSel = setS;
        return w.React.createElement(TrialDetailsWithSession, { ...detailProps, selected: sel });
      };
      const detailMount = h.mount(DetailHost, {});
      await detailMount.settle();
      setSel(tWarn);
      await detailMount.settle();
      click(button(detailMount.tree, '调整此工序'));
      await detailMount.settle();
      const machineSel = h.walk(detailMount.tree).find(n => n.type === 'select' && n.props['aria-label'] === '调整设备');
      const operatorSel = h.walk(detailMount.tree).find(n => n.type === 'select' && n.props['aria-label'] === '调整人员');
      assert.strictEqual(machineSel.props.value, m2, '不合规当前设备不自动清空');
      assert.strictEqual(operatorSel.props.value, o2, '不合规当前人员不自动清空');
      assert(visible(machineSel).includes('M2 · 不合资格车床（不符合资格）') && visible(machineSel).includes('M1 · 合格车床'), visible(machineSel));
      assert(visible(operatorSel).includes('O2 · 无授权员工（不符合资格）') && !visible(operatorSel).includes('O1 · 合格员工'), visible(operatorSel));
      const cascadeBox = h.walk(detailMount.tree).find(n => n.type === 'input' && n.props.type === 'checkbox');
      assert.strictEqual(cascadeBox.props.checked, false, '顺延后道工序默认不勾选');
      // 切换为合格设备后人员下拉立即露出合格人员，勾选顺延提交显式传 cascade_downstream: true。
      machineSel.props.onChange({ target: { value: m1 } });
      await detailMount.settle();
      const operatorSel2 = h.walk(detailMount.tree).find(n => n.type === 'select' && n.props['aria-label'] === '调整人员');
      assert(visible(operatorSel2).includes('O1 · 合格员工'), visible(operatorSel2));
      operatorSel2.props.onChange({ target: { value: o1 } });
      await detailMount.settle();
      h.walk(detailMount.tree).find(n => n.type === 'input' && n.props.type === 'checkbox').props.onChange({ target: { checked: true } });
      await detailMount.settle();
      h.walk(detailMount.tree).find(n => n.type === 'form').props.onSubmit({ preventDefault() {} });
      await detailMount.settle();
      assert.strictEqual(sentChanges.length, 1);
      assert.strictEqual(sentChanges[0].intent.input.cascade_downstream, true);
      assert.strictEqual(sentChanges[0].intent.input.machine_ref, m1);
      assert.strictEqual(sentChanges[0].intent.input.operator_ref, o1);
      detailMount.unmount();
      // 3) TrialCatalog.Directory：草稿行展示已存方案数与最近保存时间，展开本草稿方案只传 draft_ref（不带 base_kind）。
      const dirReads = [];
      h.serve({
        'GET /api/workbench/v1/trial/drafts': call => {
          dirReads.push({ path: call.path, query: call.query });
          return h.route.envelope({
            items: [{ draft_ref: d1, display_name: '正式计划 v1的试调', base_display_name: '正式计划 v1', status: 'editing',
              task_count: 2, scenario_count: 2, latest_saved_at: '2026-10-10T08:30:00', updated_at: '2026-10-10T08:00:00', local_operator: '王工',
              open_target: { kind: 'draft', draft_ref: d1 }, detail_target: '/api/workbench/v1/trial/drafts/' + d1 }],
            page: { number: 1, size: 20, total: 1, pages: 1 }
          }, { snapshot_ref: 'S'.repeat(32), as_of: '2026-10-10T09:00:00' });
        },
        'GET /api/workbench/v1/trial/scenarios': call => {
          dirReads.push({ path: call.path, query: call.query });
          return h.route.envelope({
            items: [{ scenario_ref: s1, display_name: '方案甲', base_display_name: '正式计划 v1', status: 'saved',
              task_count: 2, updated_at: '2026-10-10T08:30:00', local_operator: '王工',
              open_target: { kind: 'scenario', scenario_ref: s1 }, detail_target: '/api/workbench/v1/trial/scenarios/' + s1 }],
            page: { number: 1, size: 10, total: 1, pages: 1 }
          }, { snapshot_ref: 'S'.repeat(32), as_of: '2026-10-10T09:00:00' });
        },
      });
      const dirMount = h.mount(TrialCatalog.Directory, { revision: 1, onOpen() {}, openReason: () => '', filterBase: { scenario_ref: s1 }, fixedBase: { scenario_ref: s1 }, disabled: false });
      await dirMount.settle();
      assert.strictEqual(dirReads[0].query.base_kind, 'trial_scenario', 'scenario_ref 筛选自动映射为 base_kind=trial_scenario');
      assert(visible(dirMount.tree).includes('2 份') && visible(dirMount.tree).includes('查看方案'), visible(dirMount.tree));
      const toggleBtnBefore = button(dirMount.tree, '查看方案');
      assert.strictEqual(toggleBtnBefore.props['aria-expanded'], false);
      assert.strictEqual(toggleBtnBefore.props['aria-controls'], undefined, 'P7: 未展开草稿不声明悬挂 aria-controls');
      click(toggleBtnBefore);
      await dirMount.settle();
      const subRead = dirReads.find(r => r.path.endsWith('/trial/scenarios'));
      assert(subRead && subRead.query.draft_ref === d1 && !subRead.query.base_kind, JSON.stringify(subRead));
      assert(!h.walk(dirMount.tree).some(n => n.type === 'tr' && n.props.className === 'tt-subrow'), 'P7: 旧嵌套 tr.tt-subrow 必须归零');
      assert(!h.walk(dirMount.tree).some(n => n.type === 'td' && n.props.colSpan === 8), 'P7: 旧 colSpan=8 嵌套子行必须归零');
      const expandedRow = h.walk(dirMount.tree).find(n => n.type === 'tr' && n.props['data-trial-ref'] === d1);
      assert(expandedRow && expandedRow.props['data-scenarios-expanded'] === 'true' && expandedRow.props.className === 'tt-row-expanded', 'P7: 父行高亮已展开草稿');
      const toggleBtnAfter = h.walk(dirMount.tree).find(n => n.type === 'button' && n.props['data-trial-scenarios-toggle'] === d1);
      const scenariosPanel = h.walk(dirMount.tree).find(n => n.type === 'section' && n.props.className === 'tt-draft-scenarios');
      assert(scenariosPanel && toggleBtnAfter && scenariosPanel.props.id === toggleBtnAfter.props['aria-controls'] && scenariosPanel.props.id.endsWith('-' + d1), 'P7: 展开态按钮 aria-controls 与独立子面板 id 一致且按草稿隔离');
      assert(visible(scenariosPanel).includes('正式计划 v1的试调 的已存方案'), visible(scenariosPanel));
      assert(visible(dirMount.tree).includes('方案甲') && visible(dirMount.tree).includes('已保存'), visible(dirMount.tree));
      dirMount.unmount();
      // 4) TrialWorkspace：保存后停留在草稿并提示“已保存为方案《...》”，展示 derivation，正式根显示“按最新现场刷新”，方案页显示“从此方案另起草稿”。
      let wsSaveCount = 0;
      const noneSummary = { state: 'complete', due_evaluation_count: 0, due_eligible_count: 0, known_due_count: 0, excluded_due_count: 0, invalid_due_count: 0, unknown_due_count: 0, closed_out_batch_count: 0, completed_actual_batch_count: 0, overdue_count: 0, known_overdue_count: 0, total_tardiness_hours: 0, known_tardiness_hours: 0 };
      const wsDraft = {
        ...ganttData, updated_at: '2026-10-10T08:00:00', created_at: '2026-10-10T08:00:00',
        baseline: { plan_ref: p1, version: 1 }, unplanned_operations: [], change_history: [],
        baseline_freshness: { current: true, baseline: { plan_ref: p1, version: 1 }, current_official: { plan_ref: p1, version: 1 }, message: null },
        derivation: { kind: 'trial_scenario', from: s1, from_name: '方案甲', carried: 2, skipped: [{ operation_ref: op2, label: 'B-6 第20道', reason: '已开工' }] },
        impacts: [], impact_summary: { red: 0, orange: 0, yellow: 0, green: 0, neutral: 0 },
        time_scope: { start: '2026-10-10T08:00:00', end: '2026-10-10T12:00:00' },
        validation: { constraints_status: 'warning', issues: warnTask.issues },
        capacity: {
          start: '2026-10-10T08:00:00', end: '2026-10-10T12:00:00', state: 'available', resources: [],
          resource_common: {
            machine: { state: 'not_applicable', unknown_workload_count: 0, issues: [] },
            operator: { state: 'not_applicable', unknown_workload_count: 0, issues: [] },
          },
        },
        comparison: { changeovers: 0, changeover_reason: null, changed_operations: 1, moved_operations: 0, delivery_summary: noneSummary, before_delivery_summary: noneSummary,
          preparation_common: { after: { scheduled_setup_hours: { value: 1, known_subtotal: 1, unknown_count: 0 } }, closed_out_operations: [] } },
      };
      const readonlyResources = {
        machines: resources.machines,
        operators: resources.operators,
        authorizations: resources.authorizations,
      };
      const scenarioReadonlyEdit = {
        can_change: false,
        blocked_reasons: [{ code: 'scenario_readonly', message: '已保存的试调方案不能调整工序；如需继续调整，请从此方案另起草稿。' }],
      };
      const mkSavedScenario = (overrides = {}) => {
        const { revision: _rev, write_context: _wc, baseline_freshness: _bf, tasks: baseTasks, ...base } = wsDraft;
        const scenarioTasks = baseTasks.map((task, idx) => {
          const ref = h.reference(1900 + idx);
          return {
            ...task,
            task_ref: ref,
            row_ref: ref,
            source_task_ref: task.task_ref,
            source_row_ref: task.row_ref,
            issues: task.issues.map(issue => ({
              ...issue,
              ...(issue.task_ref === task.task_ref ? { task_ref: ref } : {}),
            })),
            edit_context: scenarioReadonlyEdit,
          };
        });
        return {
          ...base,
          scenario_ref: s1, name: '方案乙', status: 'saved',
          scenario_task_count: scenarioTasks.length, saved_at: '2026-10-10T09:00:00',
          derivation: null, resources: readonlyResources,
          tasks: scenarioTasks,
          validation: {
            ...wsDraft.validation,
            issues: scenarioTasks[0].issues,
          },
          ...overrides,
        };
      };
      let refreshPreviewMode = 'ok';
      h.serve({
        'GET /api/workbench/v1/trial/drafts/*': () => h.route.envelope(wsDraft, { snapshot_ref: 'S'.repeat(32), as_of: '2026-10-10T09:00:00' }),
        'GET /api/workbench/v1/trial/scenarios/*': () => h.route.envelope(mkSavedScenario(), { snapshot_ref: 'S'.repeat(32), as_of: '2026-10-10T09:00:00' }),
        'POST /api/workbench/v1/trial/drafts/*/save': () => {
          wsSaveCount++;
          return {
            ok: true, schema_version: 1, result: 'committed', receipt_ref: 'a'.repeat(32), replayed: false, warnings: [],
            data: mkSavedScenario(),
          };
        },
        'POST /api/workbench/v1/trial/drafts/*/refresh-preview': () => {
          if (refreshPreviewMode === '503') {
            return h.route.json(h.route.failure('server_busy', '系统正忙，请稍后重试。', { retryable: true }), 503);
          }
          if (refreshPreviewMode === '409') {
            return h.route.json(h.route.failure('no_official_plan', '还没有正式计划，不能按现场刷新。'), 409);
          }
          return h.route.envelope({
            draft_ref: d1, base: { plan_ref: p1 }, base_identity: { kind: 'official', plan_ref: p1, version: 2, display_name: '正式采用方案' },
            baseline: { plan_ref: p1, version: 2 }, scope: {}, task_count: 2, validation: { constraints_status: 'valid', issues: [] },
            derivation: { kind: 'refresh', from: d1, from_name: null, carried: 1, skipped: [] },
            write_context: { write_token: 'R'.repeat(32) }
          }, { as_of: '2026-10-10T09:00:00' });
        },
      });
      const targetUpdates = [];
      h.setStub('TrialGantt.jsx', Object.assign(() => null, { resourceNames: () => r => r, drawableResourceLanes: () => ({ batch: new Set(), machine: new Set(), operator: new Set() }) }));
      const wsMount = h.mount(TrialWorkspaceSession, {
        initialTarget: { draft_ref: d1 }, onNavigate() {}, onTargetChange: next => targetUpdates.push(next),
        renderAdoption: props => w.React.createElement('button', { type: 'button', 'data-adopt-btn': props.data.scenario_ref ? 'scenario' : 'draft' }, props.data.scenario_ref ? '采用方案' : '保存并正式采用'),
      });
      await wsMount.settle();
      const wsText = visible(wsMount.tree);
      assert(wsText.includes('沿用 2 条调整，未沿用 1 条') && wsText.includes('B-6 第20道：已开工'), wsText);
      assert(button(wsMount.tree, '按最新现场刷新'), '正式根草稿显示按最新现场刷新');
      assert(h.walk(wsMount.tree).some(n => n.props && n.props['data-adopt-btn'] === 'draft'), '编辑草稿露出保存并正式采用入口');
      click(button(wsMount.tree, '保存试调方案'));
      await wsMount.settle();
      assert.strictEqual(h.walk(wsMount.tree).filter(n => n.type === 'input' && n.props.type === 'checkbox').length, 0, '仅有黄灯提示且无未安排工序时普通保存窗不出现冲突确认复选框');
      h.walk(wsMount.tree).find(n => n.type === 'input' && n.props['aria-label'] === '试调方案名称').props.onChange({ target: { value: '方案乙' } });
      await wsMount.settle();
      click(button(wsMount.tree, '确认保存试调方案'));
      await wsMount.settle();
      assert.strictEqual(wsSaveCount, 1);
      assert.strictEqual(h.walk(wsMount.tree).find(n => n.props && n.props['data-trial-workspace'] !== undefined).props['data-open-kind'], 'draft', '保存方案后停留在当前草稿不跳走');
      assert(visible(wsMount.tree).includes('已保存为方案《方案乙》。'), visible(wsMount.tree));
      assert.strictEqual(targetUpdates.length, 0, '保存停留在当前草稿时不切目标地址');
      wsMount.unmount();
      const scMount = h.mount(TrialWorkspaceSession, { initialTarget: { scenario_ref: s1 }, onNavigate() {}, onTargetChange() {}, renderAdoption: () => null });
      await scMount.settle();
      assert(button(scMount.tree, '从此方案另起草稿'), '方案页显示从此方案另起草稿');
      assert(!button(scMount.tree, '按最新现场刷新'), '方案页不显示按最新现场刷新');
      scMount.unmount();
      // 5) TrialCatalog.Refresh：核对最新现场预检与 409 错误展示、撤下旧预检。
      const refreshCmds = { busy: false, refreshing: false, unconfirmed: false, error: null, rejection: null, isUnconfirmed: () => false, frozen: () => null, runRefresh: fn => fn(), abandon() {}, clearRejection() {}, execute: async () => true, replay: async () => true };
      const rfMount = h.mount(TrialCatalog.Refresh, { data: wsDraft, commands: refreshCmds, onClose() {} });
      await rfMount.settle();
      assert(visible(rfMount.tree).includes('正式采用方案 · v2') && visible(rfMount.tree).includes('沿用 1 条调整'), visible(rfMount.tree));
      refreshPreviewMode = '503';
      click(button(rfMount.tree, '重新核对现场'));
      await rfMount.settle();
      assert(visible(rfMount.tree).includes('系统正忙，请稍后重试。') && visible(rfMount.tree).includes('正式采用方案 · v2'), '503 瞬态失败保留已发布预检');
      refreshPreviewMode = '409';
      click(button(rfMount.tree, '重新核对现场'));
      await rfMount.settle();
      assert(visible(rfMount.tree).includes('还没有正式计划，不能按现场刷新。'), visible(rfMount.tree));
      assert(!visible(rfMount.tree).includes('正式采用方案 · v2') && button(rfMount.tree, '确认生成新草稿').props.disabled, '409 拒绝后撤下旧预检，确认按钮禁用');
      // 6) 写票到期（expires_at）、保存并采用带结案批次（草稿总工序数 > 写入正式计划工序数）与派生草稿返回根方案。
      const TrialAdoptionAction = h.module('TrialAdoptionAction.jsx').TrialAdoptionAction;
      let adoptPreviewExpiresAt = '2020-01-01T00:00:00Z';
      const saveAdoptPreviewBodies = [];
      h.serve({
        'POST /api/workbench/v1/trial/drafts/*/refresh-preview': () => h.route.envelope({
          draft_ref: d1, base: { plan_ref: p1 }, base_identity: { kind: 'official', plan_ref: p1, version: 2, display_name: '正式采用方案' },
          baseline: { plan_ref: p1, version: 2 }, scope: {}, task_count: 2, validation: { constraints_status: 'valid', issues: [] },
          derivation: { kind: 'refresh', from: d1, from_name: null, carried: 1, skipped: [] },
          write_context: { write_token: 'E'.repeat(32), expires_at: '2020-01-01T00:00:00Z' }
        }, { as_of: '2026-10-10T09:00:00' }),
        'POST /api/workbench/v1/trial/drafts/*/save-and-adopt-preview': call => {
          saveAdoptPreviewBodies.push(call.body);
          return h.route.envelope({
            draft_ref: d1, baseline: { plan_ref: p1, version: 1 }, task_count: 1,
            validation: { status: 'warning', can_adopt: true, issues: warnTask.issues },
            impact_summary: { red: 0, orange: 0, yellow: 1, green: 0, neutral: 0 },
            write_context: { write_token: 'A'.repeat(32), expires_at: adoptPreviewExpiresAt, capabilities: { 'trial.save_and_adopt': true } }
          }, { as_of: '2026-10-10T09:00:00' });
        },
      });
      click(button(rfMount.tree, '重新核对现场'));
      await rfMount.settle();
      assert(visible(rfMount.tree).includes('当前预检已过期') && button(rfMount.tree, '确认生成新草稿').props.disabled, '刷新预检过期时提示并禁用确认按钮');
      rfMount.unmount();
      const prevHandlerGetItem = w.localStorage.getItem;
      let handlerReadCount = 0;
      w.localStorage.setItem('aps_workbench_handler_v1', '钱工');
      w.localStorage.getItem = key => {
        if (key === 'aps_workbench_handler_v1') handlerReadCount += 1;
        return prevHandlerGetItem.call(w.localStorage, key);
      };
      const adoptMount = h.mount(TrialAdoptionAction, { data: wsDraft, baselineStale: false, disabled: false, beforeOpen: async () => true, onReloadDraft: async () => wsDraft, onSyncParentDraft: () => null, onNavigate() {}, onOpenScenario() {}, onAdopted() {} });
      try {
        await adoptMount.settle();
        assert.strictEqual(handlerReadCount, 0, 'Non-A #12: 开窗前不预读经办人记忆');
        click(button(adoptMount.tree, '保存并正式采用'));
        await adoptMount.settle();
        assert.strictEqual(handlerReadCount, 1, 'Non-A #12: 一步采用开窗只读 1 次本机经办人记忆（初值、脏基线与提示共享）');
        assert(visible(adoptMount.tree).includes('已按本机上次填写的经办人预填，可以直接改。'), 'Non-A #12: 复用单次读取结果展示预填提示');
        assert.deepStrictEqual(saveAdoptPreviewBodies[0], { expected_revision: 1 }, 'save-and-adopt-preview 必须携带草稿 expected_revision');
        assert(visible(adoptMount.tree).includes('完整试调草稿共 2 道工序，写入新正式计划 1 道工序'), '草稿含结案/退出行时 save-and-adopt-preview 不误报不匹配且写清两种数量');
        assert(visible(adoptMount.tree).includes('本次采用预检已过期') && button(adoptMount.tree, '确认保存并采用').props.disabled, '采用预检过期时禁用确认并提示重新预检');
        adoptPreviewExpiresAt = new Date(Date.now() + 15 * 60 * 1000).toISOString();
        click(button(adoptMount.tree, '重新预检'));
        await adoptMount.settle();
        assert.strictEqual(handlerReadCount, 1, 'Non-A #12: 窗内重新预检不重复读取经办人记忆');
        assert.deepStrictEqual(saveAdoptPreviewBodies[1], { expected_revision: 1 }, '重新预检同样携带草稿 expected_revision');
        assert(!button(adoptMount.tree, '确认保存并采用').props.disabled && visible(adoptMount.tree).includes('包含不重排时段调整提示'), '重新预检拿到新票后黄灯状态确认按钮恢复可用');
      } finally {
        w.localStorage.getItem = prevHandlerGetItem;
        w.localStorage.removeItem('aps_workbench_handler_v1');
        adoptMount.unmount();
      }
      const navCalls = [];
      h.serve({
        'GET /api/workbench/v1/trial/drafts/*': () => h.route.envelope({ ...wsDraft, base: { scenario_ref: s1 } }, { snapshot_ref: 'S'.repeat(32), as_of: '2026-10-10T09:00:00' }),
      });
      const derivedMount = h.mount(TrialWorkspaceSession, {
        initialTarget: { draft_ref: d1 }, onNavigate: (view, ctx) => navCalls.push({ view, ctx }), onTargetChange() {}, renderAdoption: () => null,
      });
      await derivedMount.settle();
      click(button(derivedMount.tree, '返回方案'));
      await derivedMount.settle();
      assert.strictEqual(navCalls.length, 1);
      assert.strictEqual(navCalls[0].view, 'analysis');
      assert.strictEqual(navCalls[0].ctx.plan_ref, p1, '从方案派生的草稿点返回方案回到根计划，不传 scenario_ref');
      assert.strictEqual(navCalls[0].ctx.scenario_ref, undefined, '返回方案不传 scenario_ref');
      derivedMount.unmount();

      // 7) TrialWorkspaceSession task_origin 正交表：同计划新建保留定位并自动选中展开详情、保存后打开方案清 origin、按最新现场刷新清 origin、未开草稿误点方案仍拦截。
      const tSource = h.reference(114), d2 = h.reference(115), p2 = h.reference(116);
      const taskOrigin = { plan_ref: p1, operation_ref: op1, task_ref: tSource };
      const originTaskRow = { ...warnTask, source_task_ref: tSource };
      const originDraft = { ...wsDraft, draft_ref: d1, base: { plan_ref: p1 }, tasks: [originTaskRow, blockTask] };
      const refreshedDraft = {
        ...wsDraft, draft_ref: d2, base: { plan_ref: p2 },
        base_identity: { kind: 'official', plan_ref: p2, version: 2, display_name: '正式采用方案' },
        baseline: { plan_ref: p2, version: 2 },
        derivation: { kind: 'refresh', from: d1, from_name: null, carried: 1, skipped: [] },
        tasks: [warnTask, blockTask],
      };
      const savedOriginScenario = mkSavedScenario({ draft_ref: d1, base: { plan_ref: p1 } });
      const checkLabel = (tree, text) => {
        const label = h.walk(tree).find(n => n.type === 'label' && visible(n).includes(text));
        assert(label, 'Missing checkbox label: ' + text);
        return h.walk(label).find(n => n.type === 'input' && n.props.type === 'checkbox');
      };
      const workspaceNode = tree => h.walk(tree).find(n => n.props && n.props['data-trial-workspace'] !== undefined);
      const detailsLayout = tree => h.walk(tree).find(n => n.props && n.props.className && n.props.className.includes('wb-gantt-detail-layout'));
      let lastGanttSelected = null, lastDetailSelected = null;
      h.setStub('TrialGantt.jsx', Object.assign(props => { lastGanttSelected = props.selected; return null; }, { resourceNames: () => r => r, drawableResourceLanes: () => ({ batch: new Set(), machine: new Set(), operator: new Set() }) }));
      h.setStub('TrialDetails.jsx', props => {
        lastDetailSelected = props.selected;
        return w.React.createElement('section', { 'data-trial-details-selected': props.selected });
      });
      h.serve({
        'POST /api/workbench/v1/trial/drafts/preview': () => h.route.envelope({
          base: { plan_ref: p1 }, base_identity: { kind: 'official', plan_ref: p1, version: 1, display_name: '正式采用方案' },
          task_count: 2, validation: { constraints_status: 'valid', issues: [] },
          write_context: { write_token: 'P'.repeat(32) },
        }, { as_of: '2026-10-10T09:00:00' }),
        'POST /api/workbench/v1/trial/drafts': () => ({
          ok: true, schema_version: 1, result: 'committed', receipt_ref: 'b'.repeat(32), replayed: false, warnings: [], data: originDraft,
        }),
        'GET /api/workbench/v1/trial/drafts': () => h.route.envelope({
          items: [{ draft_ref: d1, display_name: '正式计划 v1的试调', base_display_name: '正式计划 v1', status: 'editing',
            task_count: 2, scenario_count: 1, latest_saved_at: '2026-10-10T08:30:00', updated_at: '2026-10-10T08:00:00', local_operator: '王工',
            open_target: { kind: 'draft', draft_ref: d1 }, detail_target: '/api/workbench/v1/trial/drafts/' + d1 }],
          page: { number: 1, size: 20, total: 1, pages: 1 },
        }, { snapshot_ref: 'S'.repeat(32), as_of: '2026-10-10T09:00:00' }),
        'GET /api/workbench/v1/trial/drafts/*': call => h.route.envelope(
          call.path.endsWith('/' + d2) ? refreshedDraft : originDraft,
          { snapshot_ref: 'S'.repeat(32), as_of: '2026-10-10T09:00:00' }
        ),
        'POST /api/workbench/v1/trial/drafts/*/save': () => ({
          ok: true, schema_version: 1, result: 'committed', receipt_ref: 'c'.repeat(32), replayed: false, warnings: [], data: savedOriginScenario,
        }),
        'POST /api/workbench/v1/trial/drafts/*/refresh-preview': () => h.route.envelope({
          draft_ref: d1, base: { plan_ref: p2 }, base_identity: { kind: 'official', plan_ref: p2, version: 2, display_name: '正式采用方案' },
          baseline: { plan_ref: p2, version: 2 }, scope: {}, task_count: 2, validation: { constraints_status: 'valid', issues: [] },
          derivation: { kind: 'refresh', from: d1, from_name: null, carried: 1, skipped: [] },
          write_context: { write_token: 'R'.repeat(32) },
        }, { as_of: '2026-10-10T09:00:00' }),
        'POST /api/workbench/v1/trial/drafts/*/refresh': () => ({
          ok: true, schema_version: 1, result: 'committed', receipt_ref: 'd'.repeat(32), replayed: false, warnings: [], data: refreshedDraft,
        }),
        'GET /api/workbench/v1/trial/scenarios': () => h.route.envelope({
          items: [{ scenario_ref: s1, display_name: '方案乙', base_display_name: '正式计划 v1', status: 'saved',
            task_count: 2, updated_at: '2026-10-10T08:30:00', local_operator: '王工',
            open_target: { kind: 'scenario', scenario_ref: s1 }, detail_target: '/api/workbench/v1/trial/scenarios/' + s1 }],
          page: { number: 1, size: 20, total: 1, pages: 1 },
        }, { snapshot_ref: 'S'.repeat(32), as_of: '2026-10-10T09:00:00' }),
        'GET /api/workbench/v1/trial/scenarios/*': () => h.route.envelope(savedOriginScenario, { snapshot_ref: 'S'.repeat(32), as_of: '2026-10-10T09:00:00' }),
      });

      // ① 同计划带 task_origin 新增草稿成功后保留 task_origin 并自动选中定位工序、展开详情；
      // ② 在该草稿保存方案后点击「打开方案《方案乙》」成功切到 scenario_ref（不抛错），且 onTargetChange 不带 task_origin。
      const originUpdates = [];
      const originMount = h.mount(TrialWorkspaceSession, {
        initialTarget: { base: { plan_ref: p1 }, task_origin: taskOrigin },
        onNavigate() {}, onTargetChange: next => originUpdates.push(JSON.parse(JSON.stringify(next))), renderAdoption: () => null,
      });
      await originMount.settle();
      await originMount.settle();
      click(button(originMount.tree, '确认新增草稿'));
      await originMount.settle();
      assert.strictEqual(originUpdates.length, 1);
      assert.deepStrictEqual(originUpdates[0], { draft_ref: d1, task_origin: taskOrigin }, '同计划新增草稿必须保留 task_origin');
      assert.strictEqual(workspaceNode(originMount.tree).props['data-open-ref'], d1);
      assert.strictEqual(lastGanttSelected, tWarn, '新草稿加载后应自动选中 task_origin 对应工序');
      assert.strictEqual(lastDetailSelected, tWarn, '展开的 TrialDetails 应收到 task_origin 对应工序');
      assert.strictEqual(detailsLayout(originMount.tree).props['data-details-open'], true, '新草稿加载后应自动展开定位工序详情');
      assert(h.walk(originMount.tree).some(n => n.props && n.props['data-trial-details-selected'] === tWarn), '展开的详情面板应已挂载');

      click(button(originMount.tree, '保存试调方案'));
      await originMount.settle();
      h.walk(originMount.tree).find(n => n.type === 'input' && n.props['aria-label'] === '试调方案名称').props.onChange({ target: { value: '方案乙' } });
      await originMount.settle();
      click(button(originMount.tree, '确认保存试调方案'));
      await originMount.settle();
      click(button(originMount.tree, '打开方案《方案乙》'));
      await originMount.settle();
      assert.strictEqual(workspaceNode(originMount.tree).props['data-open-kind'], 'scenario', '已打开草稿后点击打开方案必须成功切到方案页');
      assert.strictEqual(workspaceNode(originMount.tree).props['data-open-ref'], s1);
      assert.deepStrictEqual(originUpdates.at(-1), { scenario_ref: s1 }, '打开已保存方案后 onTargetChange 不得带 task_origin');
      assert(!visible(originMount.tree).includes('请先打开对应的试调草稿，再查看已保存方案。'), '已打开草稿后打开方案不得报原任务定位拦截错');
      originMount.unmount();

      // ③ 按最新现场刷新（refresh）生成新草稿后清除 origin，onTargetChange 不带旧 task_origin，且加载新计划草稿不报来源不一致。
      const refreshUpdates = [];
      lastGanttSelected = null;
      const rfOriginMount = h.mount(TrialWorkspaceSession, {
        initialTarget: { draft_ref: d1, task_origin: taskOrigin },
        onNavigate() {}, onTargetChange: next => refreshUpdates.push(JSON.parse(JSON.stringify(next))), renderAdoption: () => null,
      });
      await rfOriginMount.settle();
      assert.strictEqual(lastGanttSelected, tWarn);
      assert.strictEqual(detailsLayout(rfOriginMount.tree).props['data-details-open'], true);
      click(button(rfOriginMount.tree, '按最新现场刷新'));
      await rfOriginMount.settle();
      await rfOriginMount.settle();
      click(button(rfOriginMount.tree, '确认生成新草稿'));
      await rfOriginMount.settle();
      assert.deepStrictEqual(refreshUpdates.at(-1), { draft_ref: d2 }, 'refresh 生成新草稿后必须清除 task_origin');
      assert.strictEqual(workspaceNode(rfOriginMount.tree).props['data-open-ref'], d2);
      assert.strictEqual(detailsLayout(rfOriginMount.tree).props['data-details-open'], undefined, 'refresh 切到新草稿后应清空选中与详情展开态');
      assert(!visible(rfOriginMount.tree).includes('当前草稿与原任务来源不一致'), 'refresh 清除 origin 后新计划草稿不得被 C.originTask 报错锁死');
      rfOriginMount.unmount();

      // ④ R2-A7：!key 尚未打开草稿时点「打开已有草稿」，目录总表与展开子面板中的已保存方案「打开」按钮均被禁点并带统一 openReason 说明，草稿「打开」按钮保持可用。
      const expectedOpenReason = '请先打开对应的试调草稿，再查看已保存方案。';
      const pickUpdates = [];
      const pickMount = h.mount(TrialWorkspaceSession, {
        initialTarget: { base: { plan_ref: p1 }, task_origin: taskOrigin },
        onNavigate() {}, onTargetChange: next => pickUpdates.push(JSON.parse(JSON.stringify(next))), renderAdoption: () => null,
      });
      await pickMount.settle();
      click(button(pickMount.tree, '打开已有草稿'));
      await pickMount.settle();
      const draftRow = h.walk(pickMount.tree).find(n => n.type === 'tr' && n.props['data-trial-ref'] === d1);
      const draftOpenBtn = button(draftRow, '打开');
      assert(draftOpenBtn && !draftOpenBtn.props.disabled && !draftOpenBtn.props['aria-disabled'] && !draftOpenBtn.props['data-wb-disabled-reason'], 'R2-A7: 原任务定位模式下草稿打开按钮必须保持可用');
      click(h.walk(draftRow).find(n => n.type === 'button' && n.props['data-trial-scenarios-toggle'] === d1));
      await pickMount.settle();
      const subPanel = h.walk(pickMount.tree).find(n => n.type === 'section' && n.props.className === 'tt-draft-scenarios');
      const subOpenBtn = button(subPanel, '打开');
      assert(subOpenBtn && (subOpenBtn.props.disabled || subOpenBtn.props['aria-disabled']), 'R2-A7: 展开子面板中的已保存方案打开按钮必须禁点');
      assert.strictEqual(subOpenBtn.props['data-wb-disabled-reason'], expectedOpenReason, 'R2-A7: 子面板方案打开按钮携带统一 openReason');
      assert.strictEqual(subOpenBtn.props.title, expectedOpenReason);
      assert(subOpenBtn.props['aria-describedby'], 'R2-A7: 子面板方案打开按钮保留可读屏说明');
      const subDesc = subOpenBtn.props['aria-describedby'].split(/\s+/).map(id => h.walk(pickMount.tree).find(n => n.props && n.props.id === id));
      assert(subDesc.some(node => node && h.text(node).includes(expectedOpenReason)), 'R2-A7: 子面板读屏说明指向统一 openReason');
      click(subOpenBtn);
      await pickMount.settle();
      assert.strictEqual(pickUpdates.length, 0, 'R2-A7: 点击禁点的子面板方案打开按钮不得切换目标');
      assert.strictEqual(workspaceNode(pickMount.tree).props['data-open-ref'], '');
      click(button(pickMount.tree, '试调方案'));
      await pickMount.settle();
      const tabScenarioRow = h.walk(pickMount.tree).find(n => n.type === 'tr' && n.props['data-trial-ref'] === s1);
      const tabOpenBtn = button(tabScenarioRow, '打开');
      assert(tabOpenBtn && (tabOpenBtn.props.disabled || tabOpenBtn.props['aria-disabled']), 'R2-A7: 试调方案总表中的打开按钮必须禁点');
      assert.strictEqual(tabOpenBtn.props['data-wb-disabled-reason'], expectedOpenReason, 'R2-A7: 总表方案打开按钮携带统一 openReason');
      assert.strictEqual(tabOpenBtn.props.title, expectedOpenReason);
      click(tabOpenBtn);
      await pickMount.settle();
      assert.strictEqual(pickUpdates.length, 0, 'R2-A7: 点击禁点的总表方案打开按钮不得切换目标地址');
      assert.strictEqual(workspaceNode(pickMount.tree).props['data-open-ref'], '');
      pickMount.unmount();

      // 8) R1 A01 + A02 多维「状态 × 事件」正交表（beforeOpen 拦截、expected_revision/sameDraft 失配、503 未决重放免疫时钟过期与父级禁用）。
      const TrialResults = h.module('TrialResults.jsx').TrialResults;
      const WorkbenchGuards = h.module('WorkbenchGuards.js');
      const prevDateNow = w.Date.now;
      let fakeNow = Date.parse('2026-10-12T10:00:00Z');
      w.Date.now = () => fakeNow;
      const isoAfter = ms => new Date(fakeNow + ms).toISOString();
      try {
        // 格①：真实 TrialWorkspaceSession + TrialDetails（editing=true 脏表单 与 commands.unconfirmed）下点击页脚「保存并正式采用」，
        // 离开守卫返回 false（beforeOpen=false）时发送 0 次预检请求且不打开采用弹窗。
        h.setStub('TrialDetails.jsx', undefined);
        let ganttSelectFn = null, ganttToggleFn = null;
        h.setStub('TrialGantt.jsx', Object.assign(props => {
          ganttSelectFn = props.onInspect;
          ganttToggleFn = props.onToggleDetails;
          return null;
        }, { resourceNames: () => r => r, drawableResourceLanes: () => ({ batch: new Set(), machine: new Set(), operator: new Set() }) }));
        const orthoPreviewBodies = [], orthoAdoptBodies = [];
        const orthoCommittedKeys = new Set();
        let orthoAdoptMode = 'ok', orthoAdoptExpiresAt = isoAfter(60000);
        h.serve({
          'GET /api/workbench/v1/trial/drafts/*': () => h.route.envelope(wsDraft, { snapshot_ref: 'S'.repeat(32), as_of: '2026-10-10T09:00:00' }),
          'POST /api/workbench/v1/trial/drafts/*/change': () => h.route.json(h.route.failure('server_busy', '系统正忙，请稍后重试。', { retryable: true }), 503),
          'POST /api/workbench/v1/trial/drafts/*/save-and-adopt-preview': call => {
            orthoPreviewBodies.push(call.body);
            return h.route.envelope({
              draft_ref: d1, baseline: { plan_ref: p1, version: 1 }, task_count: 2,
              validation: { status: 'valid', can_adopt: true, issues: [] },
              impact_summary: { red: 0, orange: 0, yellow: 0, green: 1, neutral: 1 },
              write_context: { write_token: 'U'.repeat(32), expires_at: orthoAdoptExpiresAt, capabilities: { 'trial.save_and_adopt': true } },
            }, { as_of: '2026-10-10T09:00:00' });
          },
          'POST /api/workbench/v1/trial/drafts/*/save-and-adopt': call => {
            orthoAdoptBodies.push(JSON.parse(JSON.stringify(call.body)));
            if (orthoAdoptMode === '503') {
              orthoCommittedKeys.add(call.body.request_key);
              return h.route.json(h.route.failure('server_busy', '系统正忙，请稍后重试。', { retryable: true }), 503);
            }
            const replayed = orthoCommittedKeys.has(call.body.request_key);
            orthoCommittedKeys.add(call.body.request_key);
            return {
              ok: true, schema_version: 1, result: 'committed', receipt_ref: 'e'.repeat(32), replayed, warnings: [],
              data: { scenario_ref: s1, scenario_name: call.body.input.name, official_plan: { plan_ref: p2, version: 2 }, row_count: 2 },
            };
          },
        });
        const guardPrompts = [];
        const unsubGuard = WorkbenchGuards.subscribe(prompt => { if (prompt) guardPrompts.push(prompt); });
        try {
          const wsAdoptMount = h.mount(TrialWorkspaceSession, {
            initialTarget: { draft_ref: d1 }, onNavigate() {}, onTargetChange() {},
            renderAdoption: props => w.React.createElement(TrialAdoptionAction, props),
          });
          await wsAdoptMount.settle();
          await ganttToggleFn();
          await wsAdoptMount.settle();
          await ganttSelectFn(tBlock);
          await wsAdoptMount.settle();
          click(button(wsAdoptMount.tree, '调整此工序'));
          await wsAdoptMount.settle();
          // ①a editing=true 脏表单修改：点击「保存并正式采用」弹离开守卫，选 false 拦截。
          h.walk(wsAdoptMount.tree).find(n => n.type === 'input' && n.props['aria-label'] === '调整开工')
            .props.onChange({ target: { value: '2026-10-10T09:30:00' } });
          await wsAdoptMount.settle();
          click(button(wsAdoptMount.tree, '保存并正式采用'));
          await wsAdoptMount.settle();
          assert.strictEqual(guardPrompts.length, 1, 'A01 格①a: editing=true 脏表单触发 WorkbenchGuards 离开确认');
          WorkbenchGuards.resolvePrompt(guardPrompts.at(-1).id, false);
          await wsAdoptMount.settle();
          assert.strictEqual(orthoPreviewBodies.length, 0, 'A01 格①a: beforeOpen 返回 false 发送 0 次预检请求');
          assert(!button(wsAdoptMount.tree, '确认保存并采用'), 'A01 格①a: 采用弹窗不得打开');
          // ①b commands.unconfirmed 未决命令：提交变更返回 503 进入未决态，点「保存并正式采用」选 false 同样 0 预检不开窗。
          h.walk(wsAdoptMount.tree).find(n => n.type === 'form').props.onSubmit({ preventDefault() {} });
          await wsAdoptMount.settle();
          assert(button(wsAdoptMount.tree, '重试核对上次结果'), 'A01 格①b: 503 后进入 commands.unconfirmed 未决态');
          click(button(wsAdoptMount.tree, '保存并正式采用'));
          await wsAdoptMount.settle();
          assert.strictEqual(guardPrompts.length, 2, 'A01 格①b: commands.unconfirmed 触发 WorkbenchGuards 离开确认');
          WorkbenchGuards.resolvePrompt(guardPrompts.at(-1).id, false);
          await wsAdoptMount.settle();
          assert.strictEqual(orthoPreviewBodies.length, 0, 'A01 格①b: unconfirmed 下 beforeOpen 返回 false 发送 0 次预检请求');
          assert(!button(wsAdoptMount.tree, '确认保存并采用'), 'A01 格①b: unconfirmed 下采用弹窗不得打开');
          // 清理离开未决态再卸载
          click(button(wsAdoptMount.tree, '取消编辑'));
          await wsAdoptMount.settle();
          if (guardPrompts.length > 2) WorkbenchGuards.resolvePrompt(guardPrompts.at(-1).id, true);
          await wsAdoptMount.settle();
          wsAdoptMount.unmount();
        } finally {
          unsubGuard();
        }

        // 格② + 格③：无脏态 openDialog、窗内重新预检不重复弹 beforeOpen、等待期/开窗期草稿 revision 升为 R+1 零采用请求、
        // 503 未决态重点页脚按钮不冲窗、时钟跨过 expires_at 且父级 disabled=true 时仍原样重放冻结 (write_token, request_key, input)。
        let beforeOpenCalls = 0, beforeOpenResolver = null, beforeOpenResult = true;
        const beforeOpenFn = () => {
          beforeOpenCalls += 1;
          if (beforeOpenResolver) return beforeOpenResolver();
          return Promise.resolve(beforeOpenResult);
        };
        const baseAdoptProps = {
          data: wsDraft, baselineStale: false, disabled: false, beforeOpen: beforeOpenFn, onReloadDraft: async () => wsDraft, onSyncParentDraft: () => null,
          onNavigate() {}, onOpenScenario() {}, onAdopted() {},
        };
        const orthoMount = h.mount(TrialAdoptionAction, baseAdoptProps);
        try {
          await orthoMount.settle();
          // ②a 等待 beforeOpen 期间草稿 revision 升为 R+1：beforeOpen 返回 true 后 liveRef.identity 失配，0 预检不开窗。
          let resolveWait = null;
          beforeOpenResolver = () => new Promise(r => { resolveWait = r; });
          click(button(orthoMount.tree, '保存并正式采用'));
          await orthoMount.settle();
          assert.strictEqual(beforeOpenCalls, 1);
          orthoMount.render({ ...baseAdoptProps, data: { ...wsDraft, revision: 2 } });
          await orthoMount.settle();
          resolveWait(true);
          beforeOpenResolver = null;
          await orthoMount.settle();
          assert.strictEqual(orthoPreviewBodies.length, 0, 'A01/A02 格②a: beforeOpen 等待期间 revision 升级后发 0 次预检');
          assert(!button(orthoMount.tree, '确认保存并采用'), 'A01/A02 格②a: revision 升级后不得打开旧草稿弹窗');

          // ②b 正常无脏态开窗：发 expected_revision=2；窗内点「重新预检」不重复弹 beforeOpen。
          const rev2Draft = { ...wsDraft, revision: 2 };
          click(button(orthoMount.tree, '保存并正式采用'));
          await orthoMount.settle();
          assert.strictEqual(beforeOpenCalls, 2);
          assert.strictEqual(orthoPreviewBodies.length, 1);
          assert.deepStrictEqual(orthoPreviewBodies[0], { expected_revision: 2 }, 'A02 格②b: openDialog 携带 expected_revision=2');
          click(button(orthoMount.tree, '重新预检'));
          await orthoMount.settle();
          assert.strictEqual(beforeOpenCalls, 2, 'A01 格②b: 窗内重新预检(inspect)绝不重复触发 beforeOpen');
          assert.strictEqual(orthoPreviewBodies.length, 2);
          assert.deepStrictEqual(orthoPreviewBodies[1], { expected_revision: 2 });

          // ②c 开窗期间父草稿 revision 升为 R+1 (2 -> 3)：在 effect 清理前立即点击确认，由 sameDraft 失配拦截发送 0 次采用请求；settle 后旧预检撤下。
          h.walk(orthoMount.tree).find(n => n.type === 'input' && n.props['aria-label'] === '试调方案名称')
            .props.onChange({ target: { value: '方案丙' } });
          await orthoMount.settle();
          h.walk(orthoMount.tree).find(n => n.type === 'input' && n.props['aria-label'] !== '试调方案名称')
            .props.onChange({ target: { value: '王工' } });
          await orthoMount.settle();
          orthoMount.render({ ...baseAdoptProps, data: { ...rev2Draft, revision: 3 } });
          click(button(orthoMount.tree, '确认保存并采用'));
          await orthoMount.settle();
          assert.strictEqual(orthoAdoptBodies.length, 0, 'A02 格②c: 父草稿 revision 升为 R+1 后 sameDraft 失配，发送 0 次采用请求');
          assert(button(orthoMount.tree, '确认保存并采用').props.disabled, 'A02 格②c: revision 升级后旧预检撤下，确认按钮禁用');

          // 格③：重新预检拿到 revision=3 新票后，503 进入未决重放态；再点页脚不重开/冲窗，跨期且父级 disabled=true 仍原样重放冻结请求。
          orthoAdoptExpiresAt = isoAfter(60000);
          click(button(orthoMount.tree, '重新预检'));
          await orthoMount.settle();
          assert.deepStrictEqual(orthoPreviewBodies.at(-1), { expected_revision: 3 });
          orthoAdoptMode = '503';
          click(button(orthoMount.tree, '确认保存并采用'));
          await orthoMount.settle();
          assert.strictEqual(orthoAdoptBodies.length, 1);
          const unconfRetryBtns = h.walk(orthoMount.tree).filter(n => n.type === 'button' && visible(n) === '重试核对上次结果');
          assert.strictEqual(unconfRetryBtns.length, 1, 'R7-A7: 未决态弹窗内只存在页脚唯一一个「重试核对上次结果」按钮');
          assert.strictEqual(button(orthoMount.tree, '确认保存并采用'), undefined, 'R7-A7: 未决态不再显示「确认保存并采用」按钮');
          assert.strictEqual(button(orthoMount.tree, '确认正式采用'), undefined, 'R7-A7: 未决态不再显示「确认正式采用」按钮');
          const unconfText = visible(orthoMount.tree);
          assert(unconfText.includes('上次采用请求结果尚未确认，请点击「重试核对上次结果」按原请求继续核对。'), 'R7-A7: 未决态显示未决核对状态提示: ' + unconfText);
          assert(!unconfText.includes('即可确认采用'), 'R7-A7: 未决态不再显示首次确认提示: ' + unconfText);
          assert(!unconfText.includes('将在一次确认中保存为独立试调方案'), 'R7-A7: 未决态不显示提交前将来时说明: ' + unconfText);
          const previewsBeforeReclick = orthoPreviewBodies.length;
          click(button(orthoMount.tree, '保存并正式采用'));
          await orthoMount.settle();
          assert.strictEqual(orthoPreviewBodies.length, previewsBeforeReclick, 'A01 格③: 未决态再点页脚按钮不重发预检、不冲掉弹窗');
          assert(button(orthoMount.tree, '重试核对上次结果'), 'A01 格③: 弹窗未决态保持完整');
          // 时钟跨过 write_context.expires_at 且父级 disabled 变真，点击唯一主按钮「重试核对上次结果」仍原样重放冻结的 (write_token, request_key, input)。
          fakeNow += 60000;
          orthoMount.render({ ...baseAdoptProps, data: { ...rev2Draft, revision: 3 }, disabled: true });
          await orthoMount.settle();
          assert.strictEqual(button(orthoMount.tree, '确认保存并采用'), undefined, 'R7-A7: 跨期未决态不存在确认保存并采用按钮');
          const replayConfirm = button(orthoMount.tree, '重试核对上次结果');
          assert(!replayConfirm.props.disabled, 'A01/A10/R7-A7 格③: 未决态即使过期且父级 disabled=true，唯一主按钮重试核对仍保持可用');
          orthoAdoptMode = 'ok';
          click(replayConfirm);
          await orthoMount.settle();
          assert.strictEqual(orthoAdoptBodies.length, 2, 'A01/R7-A7 格③: 点击唯一主按钮执行未决重放');
          assert.deepStrictEqual(orthoAdoptBodies[1], orthoAdoptBodies[0], 'A01 格③: 重放必须原样携带冻结的 write_token、request_key 与 input');
          assert(visible(orthoMount.tree).includes('已保存方案《方案丙》并正式采用'), visible(orthoMount.tree));
        } finally {
          orthoMount.unmount();
        }

        // 9) R1 A10 实时到期 checkExpired() 零请求拦截 + 未决命令仍走 commands.replay()：
        //    覆盖 TrialWorkspace.Finish（保存方案）、TrialCatalog.Create、TrialCatalog.Refresh、TrialDetails（工序调整）。
        const mkA10Cmd = () => {
          const state = { unconfirmed: false, execCalls: [], replayCalls: 0 };
          const make = () => ({
            busy: false, blocked: false, refreshing: false, error: null, rejection: null,
            unconfirmed: state.unconfirmed,
            isUnconfirmed: () => state.unconfirmed,
            frozen: () => (state.unconfirmed ? { writeToken: 'Z'.repeat(32), requestKey: 'k'.repeat(32) } : null),
            runRefresh: fn => fn(), abandon() {}, clearRejection() {},
            execute: async (intent, tok) => { state.execCalls.push({ intent, tok }); return true; },
            replay: async () => { state.replayCalls += 1; return true; },
          });
          return { state, make };
        };
        // A10-1: 通过真实公开入口 TrialWorkspaceSession 页脚「保存试调方案」/「放弃草稿」打开 Finish 弹窗验证实时到期拦截与未决重放。
        {
          let a10Exp = isoAfter(60000), a10Token = 'F'.repeat(32), saveMode = 'ok';
          const saveBodies = [], discardBodies = [];
          h.serve({
            'GET /api/workbench/v1/trial/drafts/*': () => h.route.envelope({
              ...wsDraft,
              validation: { constraints_status: 'blocked', issues: blockTask.issues },
              write_context: { write_token: a10Token, expires_at: a10Exp, capabilities: { 'trial.save': true, 'trial.discard': true }, blocked_reasons: [] },
            }, { snapshot_ref: 'S'.repeat(32), as_of: '2026-10-10T09:00:00' }),
            'POST /api/workbench/v1/trial/drafts/*/save': call => {
              saveBodies.push(JSON.parse(JSON.stringify(call.body)));
              if (saveMode === '503') {
                return h.route.json(h.route.failure('server_busy', '系统正忙，请稍后重试。', { retryable: true }), 503);
              }
              return {
                ok: true, schema_version: 1, result: 'committed', receipt_ref: 'f'.repeat(32), replayed: false, warnings: [],
                data: mkSavedScenario({ name: call.body.input.name }),
              };
            },
            'POST /api/workbench/v1/trial/drafts/*/discard': call => {
              discardBodies.push(JSON.parse(JSON.stringify(call.body)));
              return {
                ok: true, schema_version: 1, result: 'committed', receipt_ref: 'c'.repeat(32), replayed: false, warnings: [],
                data: { ...wsDraft, status: 'discarded' },
              };
            },
          });
          const finMount = h.mount(TrialWorkspaceSession, {
            initialTarget: { draft_ref: d1 }, onNavigate() {}, onTargetChange() {}, renderAdoption: () => null,
          });
          try {
            await finMount.settle();
            click(button(finMount.tree, '保存试调方案'));
            await finMount.settle();
            h.walk(finMount.tree).find(n => n.type === 'input' && n.props['aria-label'] === '试调方案名称')
              .props.onChange({ target: { value: '到期拦截方案' } });
            await finMount.settle();
            assert.strictEqual(button(finMount.tree, '确认保存试调方案').props.disabled, false, 'A10 Finish: 到期前按钮可用');
            fakeNow += 60000; // 重绘前时钟跨过 expires_at
            click(button(finMount.tree, '确认保存试调方案'));
            await finMount.settle();
            assert.strictEqual(saveBodies.length, 0, 'A10 Finish: 重绘前跨期由 checkExpired() 当场拦截，发 0 次写请求');
            assert.strictEqual(button(finMount.tree, '确认保存试调方案').props.disabled, true, 'A10 Finish: 实时拦截后刷新为过期禁用态');
            once(finMount.tree, '当前草稿页面已过期，请点击「刷新草稿」后再提交', 1);
            // 刷新草稿拿到新票后触发 503 进入 commands.unconfirmed，时钟跨期仍走 replay() 原样重放
            a10Token = 'G'.repeat(32);
            a10Exp = isoAfter(60000);
            click(button(finMount.tree, '刷新草稿'));
            await finMount.settle();
            await finMount.settle();
            saveMode = '503';
            click(button(finMount.tree, '确认保存试调方案'));
            await finMount.settle();
            assert.strictEqual(saveBodies.length, 1, 'A10 Finish: 新票提交发出首次保存请求并遇 503');
            const finRetryBtns = h.walk(finMount.tree).filter(n => n.type === 'button' && visible(n) === '重试核对上次结果');
            assert.strictEqual(finRetryBtns.length, 1, 'R8-A8 Finish: 未决态弹窗内仅页脚唯一一个「重试核对上次结果」按钮');
            assert.strictEqual(button(finMount.tree, '确认保存试调方案'), undefined, 'R8-A8 Finish: 未决态不再并存旧「确认保存试调方案」按钮');
            fakeNow += 60000; // 未决态跨过写票有效期
            saveMode = 'ok';
            assert.strictEqual(finRetryBtns[0].props.disabled, false, 'A10 Finish: commands.unconfirmed 跨期仍保持可重放');
            click(finRetryBtns[0]);
            await finMount.settle();
            assert.strictEqual(saveBodies.length, 2, 'A10 Finish: commands.unconfirmed 跨期重放发出第 2 次请求');
            assert.deepStrictEqual(saveBodies[1], saveBodies[0], 'A10 Finish: 重放必须原样携带冻结的 write_token、request_key 与 input');
            // 同样通过真实页脚「放弃草稿」入口验证实时到期拦截
            a10Token = 'H'.repeat(32);
            a10Exp = isoAfter(60000);
            click(button(finMount.tree, '刷新'));
            await finMount.settle();
            click(button(finMount.tree, '放弃草稿'));
            await finMount.settle();
            checkLabel(finMount.tree, '确认放弃当前草稿').props.onChange({ target: { checked: true } });
            await finMount.settle();
            assert.strictEqual(button(finMount.tree, '确认放弃').props.disabled, false, 'A10 Discard: 到期前确认放弃按钮可用');
            fakeNow += 60000;
            click(button(finMount.tree, '确认放弃'));
            await finMount.settle();
            assert.strictEqual(discardBodies.length, 0, 'A10 Discard: 重绘前跨期由 checkExpired() 拦截，发 0 次放弃请求');
            assert.strictEqual(button(finMount.tree, '确认放弃').props.disabled, true, 'A10 Discard: 实时拦截后刷新为过期禁用态');
            once(finMount.tree, '当前草稿页面已过期，请点击「刷新草稿」后再提交', 1);
          } finally {
            finMount.unmount();
          }
        }
        // A10-2: TrialCatalog.Create（新建草稿确认）
        {
          const a10Exp = isoAfter(60000);
          const cmd = mkA10Cmd();
          h.serve({
            'POST /api/workbench/v1/trial/drafts/preview': () => h.route.envelope({
              base: { plan_ref: p1 }, base_identity: { kind: 'official', plan_ref: p1, version: 1, display_name: '正式采用方案' },
              task_count: 2, validation: { constraints_status: 'valid', issues: [] },
              write_context: { write_token: 'C'.repeat(32), expires_at: a10Exp },
            }, { as_of: '2026-10-10T09:00:00' }),
          });
          const createProps = { initialBase: { plan_ref: p1 }, initialScope: {}, fixedBase: true, commands: cmd.make(), onClose() {} };
          const crMount = h.mount(TrialCatalog.Create, createProps);
          try {
            await crMount.settle();
            await crMount.settle();
            assert.strictEqual(button(crMount.tree, '确认新增草稿').props.disabled, false, 'A10 Create: 到期前按钮可用');
            fakeNow += 60000;
            click(button(crMount.tree, '确认新增草稿'));
            await crMount.settle();
            assert.strictEqual(cmd.state.execCalls.length, 0, 'A10 Create: 重绘前跨期由 checkExpired() 当场拦截，发 0 次写请求');
            assert.strictEqual(button(crMount.tree, '确认新增草稿').props.disabled, true, 'A10 Create: 实时拦截后刷新为过期禁用态');
            assert(visible(crMount.tree).includes('当前预检已过期'), visible(crMount.tree));
            cmd.state.unconfirmed = true;
            crMount.render({ ...createProps, commands: cmd.make() });
            await crMount.settle();
            const crRetryBtns = h.walk(crMount.tree).filter(n => n.type === 'button' && visible(n) === '重试核对上次结果');
            assert.strictEqual(crRetryBtns.length, 1, 'R8-A8 Create: 未决态仅页脚唯一一个「重试核对上次结果」按钮');
            assert.strictEqual(button(crMount.tree, '确认新增草稿'), undefined, 'R8-A8 Create: 未决态不再并存旧「确认新增草稿」按钮');
            click(crRetryBtns[0]);
            await crMount.settle();
            assert.strictEqual(cmd.state.replayCalls, 1, 'A10 Create: commands.unconfirmed 存在时跨期仍走 commands.replay()');
            assert.strictEqual(cmd.state.execCalls.length, 0);
          } finally {
            crMount.unmount();
          }
        }
        // A6：新增窗里的显示范围只属于来源页带入的那份来源。核对带入的来源时预检带上它；更换成别的来源后，
        //     预检与确认提交都按 {}：预检、预检归属与提交始终是同一对来源与范围。
        {
          const a6Exp = isoAfter(600000), p2 = h.reference(2190), previewBodies = [];
          const carried = { range_start: '2026-10-10T08:00:00', range_end: '2026-10-10T12:00:00', resource_type: 'machine', resource_ref: m1 };
          const planRow = (plan_ref, version, current) => ({ plan_ref, kind: 'official', display_name: '正式采用方案', version, is_current_official: current });
          h.serve({
            'POST /api/workbench/v1/trial/drafts/preview': call => {
              previewBodies.push(JSON.parse(JSON.stringify(call.body)));
              const planRef = call.body.base.plan_ref;
              return h.route.envelope({
                base: { plan_ref: planRef }, base_identity: { kind: 'official', plan_ref: planRef, version: planRef === p1 ? 1 : 2, display_name: '正式采用方案' },
                task_count: 2, validation: { constraints_status: 'valid', issues: [] },
                write_context: { write_token: (planRef === p1 ? 'C' : 'D').repeat(32), expires_at: a6Exp },
              }, { as_of: '2026-10-10T09:00:00' });
            },
            'GET /api/workbench/v1/plans': () => h.route.envelope({ plans: [planRow(p1, 1, true), planRow(p2, 2, false)], page: { has_more: false, next_cursor: null } },
              { snapshot_ref: 'P'.repeat(32), as_of: '2026-10-10T09:00:00' }),
          });
          const cmd = mkA10Cmd();
          const crMount = h.mount(TrialCatalog.Create, { initialBase: { plan_ref: p1 }, initialScope: carried, fixedBase: false, commands: cmd.make(), onClose() {} });
          try {
            await crMount.settle();
            assert.deepStrictEqual(previewBodies, [{ base: { plan_ref: p1 }, scope: carried }], 'A6: 核对带入的来源时预检带上来源页的显示范围');
            click(button(crMount.tree, '更换来源'));
            await crMount.settle();
            h.walk(crMount.tree).find(n => n.type === 'input' && n.props.type === 'radio' && n.props.name === 'trial-base' && !n.props.checked).props.onChange();
            await crMount.settle();
            click(button(crMount.tree, '核对原来源'));
            await crMount.settle();
            assert.deepStrictEqual(previewBodies.at(-1), { base: { plan_ref: p2 }, scope: {} }, 'A6: 换成别的来源后，旧的显示范围不跟到新来源');
            await crMount.settle();
            click(button(crMount.tree, '确认新增草稿'));
            await crMount.settle();
            assert.deepStrictEqual(cmd.state.execCalls.map(call => [h.clone(call.intent.input), call.tok]), [[{ base: { plan_ref: p2 }, scope: {} }, 'D'.repeat(32)]],
              'A6: 确认提交与已发布的预检是同一对来源与范围');
          } finally {
            crMount.unmount();
          }
        }
        // A10-3: TrialCatalog.Refresh（刷新草稿确认）
        {
          const a10Exp = isoAfter(60000);
          const cmd = mkA10Cmd();
          h.serve({
            'POST /api/workbench/v1/trial/drafts/*/refresh-preview': () => h.route.envelope({
              draft_ref: d1, base: { plan_ref: p2 }, base_identity: { kind: 'official', plan_ref: p2, version: 2, display_name: '正式采用方案' },
              baseline: { plan_ref: p2, version: 2 }, scope: {}, task_count: 2, validation: { constraints_status: 'valid', issues: [] },
              derivation: { kind: 'refresh', from: d1, from_name: null, carried: 1, skipped: [] },
              write_context: { write_token: 'R'.repeat(32), expires_at: a10Exp },
            }, { as_of: '2026-10-10T09:00:00' }),
          });
          const refreshProps = { data: wsDraft, commands: cmd.make(), onClose() {} };
          const refMount = h.mount(TrialCatalog.Refresh, refreshProps);
          try {
            await refMount.settle();
            await refMount.settle();
            assert.strictEqual(button(refMount.tree, '确认生成新草稿').props.disabled, false, 'A10 Refresh: 到期前按钮可用');
            fakeNow += 60000;
            click(button(refMount.tree, '确认生成新草稿'));
            await refMount.settle();
            assert.strictEqual(cmd.state.execCalls.length, 0, 'A10 Refresh: 重绘前跨期由 checkExpired() 当场拦截，发 0 次写请求');
            assert.strictEqual(button(refMount.tree, '确认生成新草稿').props.disabled, true, 'A10 Refresh: 实时拦截后刷新为过期禁用态');
            assert(visible(refMount.tree).includes('当前预检已过期'), visible(refMount.tree));
            cmd.state.unconfirmed = true;
            refMount.render({ ...refreshProps, commands: cmd.make() });
            await refMount.settle();
            const refRetryBtns = h.walk(refMount.tree).filter(n => n.type === 'button' && visible(n) === '重试核对上次结果');
            assert.strictEqual(refRetryBtns.length, 1, 'R8-A8 Refresh: 未决态仅页脚唯一一个「重试核对上次结果」按钮');
            assert.strictEqual(button(refMount.tree, '确认生成新草稿'), undefined, 'R8-A8 Refresh: 未决态不再并存旧「确认生成新草稿」按钮');
            click(refRetryBtns[0]);
            await refMount.settle();
            assert.strictEqual(cmd.state.replayCalls, 1, 'A10 Refresh: commands.unconfirmed 存在时跨期仍走 commands.replay()');
            assert.strictEqual(cmd.state.execCalls.length, 0);
          } finally {
            refMount.unmount();
          }
        }
        // A10-4: TrialDetails（工序调整提交）
        {
          const a10Exp = isoAfter(60000);
          const cmd = mkA10Cmd();
          const detailExpData = {
            ...ganttData,
            write_context: { ...ganttData.write_context, expires_at: a10Exp },
          };
          let setA10Sel = null;
          const A10DetailHost = props => {
            const [sel, setS] = w.React.useState(null);
            setA10Sel = setS;
            return w.React.createElement(TrialDetailsWithSession, { ...props, selected: sel });
          };
          const a10DetailProps = {
            data: detailExpData, commands: cmd.make(), basis: { usable: () => true },
            onSelect() {}, onRecheck: async () => true,
            guardOwner: 'a10-detail', inspectFocus: { current: null }, onCollapse() {},
          };
          const dtMount = h.mount(A10DetailHost, a10DetailProps);
          try {
            await dtMount.settle();
            setA10Sel(tBlock);
            await dtMount.settle();
            click(button(dtMount.tree, '调整此工序'));
            await dtMount.settle();
            assert.strictEqual(button(dtMount.tree, '保存调整').props.disabled, false, 'A10 TrialDetails: 到期前保存调整可用');
            fakeNow += 60000;
            h.walk(dtMount.tree).find(n => n.type === 'form').props.onSubmit({ preventDefault() {} });
            await dtMount.settle();
            assert.strictEqual(cmd.state.execCalls.length, 0, 'A10 TrialDetails: 重绘前跨期由 checkExpired() 当场拦截，发 0 次写请求');
            assert.strictEqual(button(dtMount.tree, '保存调整').props.disabled, true, 'A10 TrialDetails: 实时拦截后刷新为过期禁用态');
            once(dtMount.tree, '当前草稿页面已过期，请点击「刷新工序」后再保存调整', 1);
            cmd.state.unconfirmed = true;
            dtMount.render({ ...a10DetailProps, commands: cmd.make() });
            await dtMount.settle();
            const dtRetryBtns = h.walk(dtMount.tree).filter(n => n.type === 'button' && visible(n) === '重试核对上次结果');
            assert.strictEqual(dtRetryBtns.length, 1, 'R8-A8 TrialDetails: 未决态表单内仅唯一一个「重试核对上次结果」提交按钮');
            assert.strictEqual(dtRetryBtns[0].props.type, 'submit', 'R8-A8 TrialDetails: 唯一重放按钮保留 type=submit 承接键盘回车');
            assert.strictEqual(button(dtMount.tree, '保存调整'), undefined, 'R8-A8 TrialDetails: 未决态不再并存旧「保存调整」按钮');
            h.walk(dtMount.tree).find(n => n.type === 'form').props.onSubmit({ preventDefault() {} });
            await dtMount.settle();
            assert.strictEqual(cmd.state.replayCalls, 1, 'A10 TrialDetails: commands.unconfirmed 存在时跨期仍走 commands.replay()');
            assert.strictEqual(cmd.state.execCalls.length, 0);
          } finally {
            dtMount.unmount();
          }
        }
      } finally {
        w.Date.now = prevDateNow;
      }

      // 10) R1 A12：TrialDetails 编辑工序时当前设备合格人员池为空（[]）且原派人员不合格（operatorIneligible），两条提示并存互不吞没。
      {
        const emptyPoolTask = mkTask(h.reference(121), op1, 10, [], { machine_ref: m1, operator_ref: o2, operator_label: '无授权员工', changed: true, change_kind: 'trial_edit' });
        const emptyPoolData = {
          ...ganttData,
          tasks: [emptyPoolTask],
          resources: {
            ...resources,
            machines_by_op_type: { [ot1]: [m1] },
            operators_by_op_type_machine: { [ot1]: { [m1]: [] } },
          },
        };
        let setA12Sel = null;
        const A12DetailHost = props => {
          const [sel, setS] = w.React.useState(null);
          setA12Sel = setS;
          return w.React.createElement(TrialDetailsWithSession, { ...props, selected: sel });
        };
        const a12Mount = h.mount(A12DetailHost, {
          data: emptyPoolData,
          commands: { busy: false, blocked: false, unconfirmed: false, error: null, clearRejection() {}, execute: async () => true, replay: async () => true },
          basis: { usable: () => true }, onSelect() {}, onRecheck: async () => true,
          guardOwner: 'a12-detail', inspectFocus: { current: null }, onCollapse() {},
        });
        await a12Mount.settle();
        setA12Sel(emptyPoolTask.task_ref);
        await a12Mount.settle();
        click(button(a12Mount.tree, '调整此工序'));
        await a12Mount.settle();
        const noticeTexts = h.walk(a12Mount.tree)
          .filter(n => n.type === 'p' && n.props.className === 'tt-notice')
          .map(n => visible(n));
        assert(noticeTexts.some(t => t.includes('没有符合工种与授权的人员，请到资料总览补资格或授权。')), 'A12: 空合格人员池提示必须可见: ' + JSON.stringify(noticeTexts));
        assert(noticeTexts.some(t => t.includes('当前所选设备或人员不符合工种资格或人机授权，正式采用时会被拦截。')), 'A12: 不合格原派人员警告必须同时可见: ' + JSON.stringify(noticeTexts));
        assert.strictEqual(noticeTexts.length, 2, 'A12: 两条提示独立渲染互不吞没');
        a12Mount.unmount();
      }

      // 11) R1 A08 + P7 A8/B7：TrialCatalog DraftScenarios 独立生命周期、延迟父回包保页保票、父失败保留、父成功移出自动收起不抢焦点、
      //     两草稿独立 aria-controls、真实焦点归属与触发器不可见时的目录稳定控件回退、以及 revision 推进重置契约。
      {
        const draftQueries = [], scenQueries = [];
        const d2 = h.reference(121), dOther = h.reference(123);
        const snap1 = '1'.repeat(32), snap2 = '2'.repeat(32);
        let activeSnap = snap1;
        const makeDraftRow = (ref, name, count) => ({
          draft_ref: ref, display_name: name, base_display_name: '正式计划 v1', status: 'editing',
          task_count: 2, scenario_count: count, latest_saved_at: '2026-10-10T08:30:00', updated_at: '2026-10-10T08:00:00', local_operator: '王工',
          open_target: { kind: 'draft', draft_ref: ref }, detail_target: '/api/workbench/v1/trial/drafts/' + ref,
        });
        const draftEnvelope = (items, page = { number: 1, size: 20, total: items.length, pages: 1 }) => h.route.envelope({
          items, page,
        }, { snapshot_ref: 'D'.repeat(32), as_of: '2026-10-10T09:00:00' });
        let draftsHandler = () => draftEnvelope([makeDraftRow(d1, '正式计划 v1的试调', 12), makeDraftRow(d2, '第二份草稿', 2)]);
        h.serve({
          'GET /api/workbench/v1/trial/drafts': call => {
            draftQueries.push({ ...call.query });
            return draftsHandler(call);
          },
          'GET /api/workbench/v1/trial/scenarios': call => {
            scenQueries.push({ ...call.query });
            const pageNum = Number(call.query.page || 1);
            const prefix = call.query.draft_ref === d2 ? '草稿二方案' : '方案';
            return h.route.envelope({
              items: [{ scenario_ref: pageNum === 1 ? s1 : h.reference(122), display_name: prefix + '第' + pageNum + '页',
                base_display_name: '正式计划 v1', status: 'saved', task_count: 2, updated_at: '2026-10-10T08:30:00', local_operator: '王工',
                open_target: { kind: 'scenario', scenario_ref: pageNum === 1 ? s1 : h.reference(122) }, detail_target: '/api/workbench/v1/trial/scenarios/' + s1 }],
              page: { number: pageNum, size: 10, total: 12, pages: 2 },
            }, { snapshot_ref: call.query.snapshot_ref || activeSnap, as_of: '2026-10-10T09:00:00' });
          },
        });
        const a08Mount = h.mount(TrialCatalog.Directory, { revision: 1, onOpen() {}, openReason: () => '', filterBase: null, fixedBase: null, disabled: false });
        try {
          await a08Mount.settle();
          const dirSection = h.walk(a08Mount.tree).find(n => n.type === 'section' && n.props.className === 'tt-directory');
          dirSection.dom.querySelector = h.query(a08Mount);
          const toggleOf = ref => h.walk(a08Mount.tree).find(n => n.type === 'button' && n.props['data-trial-scenarios-toggle'] === ref);
          const panelOf = () => h.walk(a08Mount.tree).find(n => n.type === 'section' && n.props.className === 'tt-draft-scenarios');
          const headingOf = () => h.walk(a08Mount.tree).find(n => n.type === 'h3' && visible(n).includes('的已存方案'));

          // (1) 展开 d1：首次第 1 页无票、真实焦点落子面板标题、d2 不指向 d1 面板
          click(toggleOf(d1));
          await a08Mount.settle();
          assert.strictEqual(scenQueries.length, 1);
          assert.strictEqual(scenQueries[0].draft_ref, d1);
          assert.strictEqual(scenQueries[0].page, '1');
          assert.strictEqual(scenQueries[0].snapshot_ref, undefined, 'A08: 首次读取第 1 页不带 snapshot_ref');
          const panelD1 = panelOf();
          const panelD1Id = panelD1.props.id;
          assert.strictEqual(toggleOf(d1).props['aria-controls'], panelD1Id, 'P7: d1 展开态按钮指向 d1 子面板');
          assert.strictEqual(toggleOf(d2).props['aria-controls'], undefined, 'P7: 未展开的 d2 按钮绝不指向 d1 子面板');
          assert.strictEqual(w.document.activeElement, headingOf().dom, 'B7: 展开 d1 后真实 document.activeElement 落在子面板标题');

          // (2) 翻到第 2 页携带 snap1
          click(h.walk(a08Mount.tree).find(n => n.type === 'button' && n.props['aria-label'] === '本草稿方案下一页'));
          await a08Mount.settle();
          assert.strictEqual(scenQueries.length, 2);
          assert.strictEqual(scenQueries[1].page, '2');
          assert.strictEqual(scenQueries[1].snapshot_ref, snap1, 'A08: 翻到第 2 页必须携带第 1 页响应的 meta.snapshot_ref');
          assert(visible(panelOf()).includes('方案第2页'));

          // (3) 延迟父目录刷新：父 read.result 暂空期间子面板保持挂载、保留第 2 页与原票且零二次子读；
          //     父成功回包仍含 d1 且更新 display_name 时同步更新标题、保持第 2 页且不抢焦点。
          let resolveDelayedDrafts = null;
          draftsHandler = () => new Promise(resolve => { resolveDelayedDrafts = resolve; });
          const filterFocusMarker = { kind: 'filter-control' };
          w.document.activeElement = filterFocusMarker;
          click(h.walk(a08Mount.tree).find(n => n.type === 'button' && n.props['aria-label'] === '刷新试调列表'));
          await a08Mount.settle();
          assert(panelOf() && visible(panelOf()).includes('方案第2页'), 'A8: 父目录刷新在途期间子面板必须保持挂载并停在第 2 页');
          assert.strictEqual(scenQueries.length, 2, 'A8: 父目录刷新在途期间不得触发额外子读取');
          resolveDelayedDrafts(draftEnvelope([makeDraftRow(d1, '正式计划 v1的试调（新名）', 12), makeDraftRow(d2, '第二份草稿', 2)]));
          await a08Mount.settle();
          assert(panelOf() && visible(panelOf()).includes('正式计划 v1的试调（新名） 的已存方案') && visible(panelOf()).includes('方案第2页'), 'A8: 父成功回包仍含 d1 时同步更新标题并保留第 2 页');
          assert.strictEqual(scenQueries.length, 2, 'A8: 父成功回包仍含 d1 时不得重发子读取');
          assert.strictEqual(w.document.activeElement, filterFocusMarker, 'A8: 父刷新成功保留子会话时不得抢夺焦点');

          // (4) 父目录请求失败：保留子面板与第 2 页，父层展示错误；此时触发按钮暂不可见，点子面板「收起」焦点回退到目录稳定控件
          draftsHandler = () => h.route.json(h.route.failure('storage_failure', '目录暂时不可用', { retryable: true }), 503);
          click(h.walk(a08Mount.tree).find(n => n.type === 'button' && n.props['aria-label'] === '刷新试调列表'));
          await a08Mount.settle();
          assert(visible(a08Mount.tree).includes('目录暂时不可用'), 'A8: 父请求失败由父层表达读取错误');
          assert(panelOf() && visible(panelOf()).includes('方案第2页'), 'A8: 父请求失败时必须保留已展开子面板');
          assert.strictEqual(scenQueries.length, 2, 'A8: 父请求失败时不得重发子读取');
          click(button(panelOf(), '收起'));
          await a08Mount.settle();
          assert(!panelOf(), 'A8: 在父表行不可见期间点收起立即卸载子面板');
          assert.strictEqual(w.document.activeElement && w.document.activeElement.props && w.document.activeElement.props['aria-selected'], true, 'A8/B7: 触发按钮暂不可见时焦点回退到目录稳定控件（当前页签）');

          // (5) 恢复父目录并展开 d1 后切换到 d2：两草稿面板 ID 与 aria-controls 互不串台，真实焦点落到 d2 标题；收起 d2 焦点回到 d2 触发按钮
          draftsHandler = () => draftEnvelope([makeDraftRow(d1, '正式计划 v1的试调', 12), makeDraftRow(d2, '第二份草稿', 2)]);
          click(h.walk(a08Mount.tree).find(n => n.type === 'button' && n.props['aria-label'] === '刷新试调列表'));
          await a08Mount.settle();
          click(toggleOf(d1));
          await a08Mount.settle();
          assert.strictEqual(scenQueries.length, 3);
          const panelD1AgainId = panelOf().props.id;
          w.document.activeElement = null;
          click(toggleOf(d2));
          await a08Mount.settle();
          assert.strictEqual(scenQueries.length, 4);
          assert.strictEqual(scenQueries[3].draft_ref, d2);
          assert.strictEqual(scenQueries[3].page, '1');
          assert.strictEqual(scenQueries[3].snapshot_ref, undefined, 'A8: 切到草稿 d2 时从第 1 页无票读取');
          const panelD2 = panelOf();
          assert(panelD2 && panelD2.props.id !== panelD1AgainId, 'P7: d1 与 d2 子面板 ID 必须互异');
          assert.strictEqual(toggleOf(d2).props['aria-controls'], panelD2.props.id, 'P7: d2 展开态按钮指向 d2 面板');
          assert.strictEqual(toggleOf(d1).props['aria-controls'], undefined, 'P7: 切走后 d1 按钮不再声明 aria-controls');
          assert.strictEqual(w.document.activeElement, headingOf().dom, 'B7: 切到 d2 时真实焦点移至 d2 面板标题');
          click(toggleOf(d2));
          await a08Mount.settle();
          assert(!panelOf(), 'P7: 收起 d2 后卸载子面板');
          assert.strictEqual(w.document.activeElement && w.document.activeElement.props && w.document.activeElement.props['data-trial-scenarios-toggle'], d2, 'B7: 收起时真实焦点归还 d2 触发按钮');

          // (6) 子刷新清旧票、翻第 2 页持新票、工作区 revision 推进（1 -> 2）按 key 重置为第 1 页无票且不抢焦点
          click(toggleOf(d1));
          await a08Mount.settle();
          assert.strictEqual(scenQueries.length, 5);
          activeSnap = snap2;
          click(h.walk(a08Mount.tree).find(n => n.type === 'button' && n.props['aria-label'] === '刷新本草稿方案列表'));
          await a08Mount.settle();
          assert.strictEqual(scenQueries.length, 6);
          assert.strictEqual(scenQueries[5].page, '1', 'A08: 点击刷新重置回第 1 页');
          assert.strictEqual(scenQueries[5].snapshot_ref, undefined, 'A08: 点击刷新清掉旧 snapshot_ref');
          click(h.walk(a08Mount.tree).find(n => n.type === 'button' && n.props['aria-label'] === '本草稿方案下一页'));
          await a08Mount.settle();
          assert.strictEqual(scenQueries.length, 7);
          assert.strictEqual(scenQueries[6].page, '2');
          assert.strictEqual(scenQueries[6].snapshot_ref, snap2);
          const revMarker = { kind: 'workspace-control' };
          w.document.activeElement = revMarker;
          a08Mount.render({ revision: 2, onOpen() {}, openReason: () => '', filterBase: null, fixedBase: null, disabled: false });
          await a08Mount.settle();
          assert.strictEqual(scenQueries.length, 8);
          assert.strictEqual(scenQueries[7].page, '1', 'A08: 草稿 revision 递增时重置回第 1 页');
          assert.strictEqual(scenQueries[7].snapshot_ref, undefined, 'A08: 草稿 revision 递增时不得带旧 snapshot_ref');
          assert.strictEqual(w.document.activeElement, revMarker, 'P7: 后台 revision 推进不得抢夺焦点');

          // (7) 父目录成功回包确认不含 d1：自动收起且不抢用户在筛选/翻页控件上的焦点
          draftsHandler = () => draftEnvelope([makeDraftRow(dOther, '第2页草稿', 1)]);
          const pagerMarker = { kind: 'pager-control' };
          w.document.activeElement = pagerMarker;
          click(h.walk(a08Mount.tree).find(n => n.type === 'button' && n.props['aria-label'] === '刷新试调列表'));
          await a08Mount.settle();
          assert(!panelOf(), 'A8: 父成功回包确认不含 d1 后自动收起子面板');
          assert.strictEqual(w.document.activeElement, pagerMarker, 'A8: 父移出导致自动收起不得抢夺用户当前控件焦点');

          // (8) R2-A7：重选当前「试调草稿」页签（点击与键盘 Home）保留 editing 筛选、第 2 页与展开子面板且零新增请求；真正切到「试调方案」时立即清空子面板
          draftsHandler = call => draftEnvelope([makeDraftRow(dOther, '第2页草稿', 12)], { number: Number(call.query.page || 1), size: Number(call.query.size || 20), total: 25, pages: 2 });
          const statusSelect = () => h.walk(a08Mount.tree).find(n => n.type === 'select' && n.props['aria-label'] === '列表状态');
          statusSelect().props.onChange({ target: { value: 'editing' } });
          await a08Mount.settle();
          click(h.walk(a08Mount.tree).find(n => n.type === 'button' && n.props['aria-label'] === '列表下一页'));
          await a08Mount.settle();
          assert.strictEqual(draftQueries.at(-1).status, 'editing');
          assert.strictEqual(draftQueries.at(-1).page, '2');
          assert.strictEqual(draftQueries.at(-1).snapshot_ref, 'D'.repeat(32));
          click(toggleOf(dOther));
          await a08Mount.settle();
          assert(panelOf(), '展开 dOther 子面板');
          const draftsTab = () => h.walk(a08Mount.tree).find(n => n.type === 'button' && n.props.role === 'tab' && visible(n) === '试调草稿');
          const draftReqBefore = draftQueries.length, scenReqBefore = scenQueries.length;
          click(draftsTab());
          await a08Mount.settle();
          let homeFocusCount = 0;
          draftsTab().props.onKeyDown({ key: 'Home', preventDefault() {}, currentTarget: { parentElement: { children: [{ focus() { homeFocusCount += 1; } }, { focus() {} }] } } });
          await a08Mount.settle();
          assert.strictEqual(homeFocusCount, 1, 'R3: 同页签 Home 仍将焦点移至首项但不派发 onChange');
          assert.strictEqual(draftQueries.length, draftReqBefore, 'R2-A7: 重选当前「试调草稿」页签不得触发额外草稿列表读取');
          assert.strictEqual(scenQueries.length, scenReqBefore, 'R2-A7: 重选当前「试调草稿」页签不得触发额外方案子面板读取');
          assert.strictEqual(statusSelect().props.value, 'editing', 'R2-A7: 重选当前页签必须保留 editing 筛选状态');
          assert(visible(a08Mount.tree).includes('第 2 / 2 页'), 'R2-A7: 重选当前页签必须保留第 2 页位置: ' + visible(a08Mount.tree));
          assert(panelOf(), 'R2-A7: 重选当前页签必须保留已展开子面板');
          click(h.walk(a08Mount.tree).find(n => n.type === 'button' && n.props.role === 'tab' && visible(n) === '试调方案'));
          await a08Mount.settle();
          assert(!panelOf(), 'A8: 切到试调方案 tab 立即关闭已展开子面板');
          assert.strictEqual(scenQueries.length, scenReqBefore + 1, 'R2-A7: 真正切到试调方案页签触发方案列表读取');
          assert.strictEqual(scenQueries.at(-1).status, 'all');
          assert.strictEqual(scenQueries.at(-1).page, '1');
        } finally {
          a08Mount.unmount();
        }
      }

      // 12) R1 A07：TrialResults 查看已存方案（scenario_ref 非空且 task.task_ref !== task.source_task_ref）时，
      //     在「调整记录」页签点击主调整行与顺延 cascaded 工序按钮均经 source_task_ref 命中任务并向 onSelect 传入当前视图的 task.task_ref。
      {
        const tScenMain = h.reference(131), tDraftMain = h.reference(132);
        const tScenCasc = h.reference(133), tDraftCasc = h.reference(134);
        const scenMainTask = mkTask(tScenMain, op1, 10, [], { sequence: 10, source_task_ref: tDraftMain, process_label: '车削' });
        const scenCascTask = mkTask(tScenCasc, op2, 20, [], { sequence: 20, source_task_ref: tDraftCasc, process_label: '铣削', piece_id: 'A' });
        const savedScenarioData = mkSavedScenario({
          name: '方案定位测试',
          tasks: [scenMainTask, scenCascTask],
          change_history: [{
            change_ref: h.reference(135), recorded_at: '2026-10-10T08:15:00', local_operator: '王工',
            task_ref: tDraftMain,
            before: { machine_ref: m1, operator_ref: o1, start: '2026-10-10T08:00:00', end: '2026-10-10T10:00:00' },
            after: { machine_ref: m1, operator_ref: o1, start: '2026-10-10T09:00:00', end: '2026-10-10T11:00:00' },
            cascaded: [{
              task_ref: tDraftCasc,
              before: { start: '2026-10-10T10:00:00', end: '2026-10-10T12:00:00' },
              after: { start: '2026-10-10T11:00:00', end: '2026-10-10T13:00:00' },
            }],
            validation: { constraints_status: 'valid' },
          }],
        });
        const selectedRefs = [];
        const resMount = h.mount(TrialResults.Results, {
          data: savedScenarioData, adoptions: 0, onSelect: ref => selectedRefs.push(ref),
        });
        await resMount.settle();
        click(h.walk(resMount.tree).find(n => n.type === 'button' && n.props.role === 'tab' && visible(n).startsWith('调整记录')));
        await resMount.settle();
        const mainBtn = h.walk(resMount.tree).find(n => n.type === 'button' && visible(n) === 'B-6 · 10 车削');
        assert(mainBtn, 'A07: 主调整行必须通过 source_task_ref 渲染为可点击定位按钮');
        click(mainBtn);
        const cascList = h.walk(resMount.tree).find(n => n.type === 'ul' && n.props.className === 'tt-cascaded-list');
        assert(cascList, 'A07: 顺延列表必须存在');
        const cascBtn = h.walk(cascList).find(n => n.type === 'button' && h.text(n) === 'B-6 · 20 铣削（分件 A）');
        assert(cascBtn, 'A07: 顺延 cascaded 工序必须通过 source_task_ref 渲染为可点击定位按钮');
        assert(mainBtn.props['data-wb-print-value'] && cascBtn.props['data-wb-print-value'], '调整记录的调整工序与顺延工序按钮写的是工序名，打印时随表保留');
        click(cascBtn);
        assert.deepStrictEqual(selectedRefs, [tScenMain, tScenCasc], 'A07: 主调整行与顺延工序均必须向 onSelect 传入当前方案视图的 task.task_ref');
        resMount.unmount();
      }

      // 13) R2-A05：打开 TrialDetails 工序编辑器，仅勾选「顺延后道工序」即激活脏守卫（切工序/收起详情/点页脚一步采用均弹确认，
      //     取消离开保留勾选，后台刷新草稿保留本地顺延勾选，取消勾选且其余未改恢复干净）。
      {
        h.setStub('TrialDetails.jsx', undefined);
        let a05Select = null, a05Toggle = null;
        h.setStub('TrialGantt.jsx', Object.assign(props => {
          a05Select = props.onInspect;
          a05Toggle = props.onToggleDetails;
          return null;
        }, { resourceNames: () => r => r, drawableResourceLanes: () => ({ batch: new Set(), machine: new Set(), operator: new Set() }) }));
        let a05DraftVersion = 1;
        const a05PreviewCalls = [];
        const a05ValidExpiry = () => new Date(Date.now() + 15 * 60 * 1000).toISOString();
        h.serve({
          'GET /api/workbench/v1/trial/drafts/*': () => {
            const taskBlock = a05DraftVersion === 1
              ? blockTask
              : { ...blockTask, start: '2026-10-10T09:15:00', end: '2026-10-10T11:15:00', changed: true, change_kind: 'trial_edit' };
            return h.route.envelope({
              ...wsDraft,
              revision: a05DraftVersion,
              tasks: [warnTask, taskBlock],
              write_context: { write_token: (a05DraftVersion === 1 ? 'A' : 'B').repeat(32), expires_at: a05ValidExpiry(), capabilities: { 'trial.save': true, 'trial.discard': true, 'trial.change': true }, blocked_reasons: [] },
            }, { snapshot_ref: 'S'.repeat(32), as_of: '2026-10-10T09:00:00' });
          },
          'POST /api/workbench/v1/trial/drafts/*/save-and-adopt-preview': call => {
            a05PreviewCalls.push(call.body);
            return h.route.envelope({
              draft_ref: d1, baseline: { plan_ref: p1, version: 1 }, task_count: 2,
              validation: { status: 'valid', can_adopt: true, issues: [] },
              impact_summary: { red: 0, orange: 0, yellow: 0, green: 1, neutral: 1 },
              write_context: { write_token: 'C'.repeat(32), expires_at: a05ValidExpiry(), capabilities: { 'trial.save_and_adopt': true } },
            }, { as_of: '2026-10-10T09:00:00' });
          },
        });
        const a05Prompts = [];
        const unsubA05 = WorkbenchGuards.subscribe(p => { if (p) a05Prompts.push(p); });
        const a05Mount = h.mount(TrialWorkspaceSession, {
          initialTarget: { draft_ref: d1 }, onNavigate() {}, onTargetChange() {},
          renderAdoption: props => w.React.createElement(TrialAdoptionAction, props),
        });
        try {
          await a05Mount.settle();
          await a05Toggle();
          await a05Mount.settle();
          await a05Select(tBlock);
          await a05Mount.settle();
          click(button(a05Mount.tree, '调整此工序'));
          await a05Mount.settle();
          const cascadeInput = () => checkLabel(a05Mount.tree, '顺延后道工序');
          assert.strictEqual(cascadeInput().props.checked, false, 'R2-A05: 初始未勾选顺延');
          // 仅勾选「顺延后道工序」，其余字段保持原值
          cascadeInput().props.onChange({ target: { checked: true } });
          await a05Mount.settle();
          assert.strictEqual(cascadeInput().props.checked, true, 'R2-A05: 已勾选顺延后道工序');
          // ① 切工序弹离开确认，取消离开保留勾选
          const switchPromise = a05Select(tWarn);
          await a05Mount.settle();
          assert.strictEqual(a05Prompts.length, 1, 'R2-A05: 仅勾选顺延切工序必须弹出离开确认');
          WorkbenchGuards.resolvePrompt(a05Prompts.at(-1).id, false);
          await switchPromise;
          await a05Mount.settle();
          assert.strictEqual(cascadeInput().props.checked, true, 'R2-A05: 切工序取消离开后保留顺延勾选');
          // ② 收起详情不销毁持续挂载的编辑会话、不误弹确认；收起后再点「保存并正式采用」仍触发离开确认，取消离开自动回焦到编辑工序并展开详情、保留勾选
          click(button(a05Mount.tree, '收起详情'));
          await a05Mount.settle();
          assert.strictEqual(a05Prompts.length, 1, 'R2-A05: 收起详情保持编辑会话存活，不额外弹窗');
          assert.strictEqual(detailsLayout(a05Mount.tree).props['data-details-open'], undefined, 'R2-A05: 详情抽屉已收起');
          // ③ 抽屉收起状态下点击页脚「保存并正式采用」（一步采用）仍弹离开确认，取消离开发送 0 次预检且自动恢复展开详情并保留勾选
          click(button(a05Mount.tree, '保存并正式采用'));
          await a05Mount.settle();
          assert.strictEqual(a05Prompts.length, 2, 'R2-A05: 抽屉收起后点一步采用仍必须弹出离开确认');
          WorkbenchGuards.resolvePrompt(a05Prompts.at(-1).id, false);
          await a05Mount.settle();
          assert.strictEqual(a05PreviewCalls.length, 0, 'R2-A05: 取消离开后一步采用发 0 次预检');
          assert(!button(a05Mount.tree, '确认保存并采用'), 'R2-A05: 取消离开后一步采用弹窗不得打开');
          assert.strictEqual(detailsLayout(a05Mount.tree).props['data-details-open'], true, 'R2-A05: 取消离开自动回焦编辑工序并重新展开详情');
          assert.strictEqual(cascadeInput().props.checked, true, 'R2-A05: 取消一步采用后仍保留顺延勾选');
          // ④ 后台刷新草稿（远端 task.start 变化触发 reconcileDraft 三路合并）：保留本地顺延勾选
          a05DraftVersion = 2;
          click(button(a05Mount.tree, '刷新工序'));
          await a05Mount.settle();
          assert.strictEqual(cascadeInput().props.checked, true, 'R2-A05: 后台刷新草稿后必须保留本地顺延勾选');
          // ⑤ 取消勾选「顺延后道工序」且其余未改恢复干净：切工序与收起详情不再弹出确认
          cascadeInput().props.onChange({ target: { checked: false } });
          await a05Mount.settle();
          const cleanSwitch = await a05Select(tWarn);
          await a05Mount.settle();
          assert.strictEqual(cleanSwitch, true, 'R2-A05: 取消勾选后恢复干净可直接切工序');
          assert.strictEqual(a05Prompts.length, 2, 'R2-A05: 恢复干净切工序不弹离开确认');
          click(button(a05Mount.tree, '收起详情'));
          await a05Mount.settle();
          assert.strictEqual(a05Prompts.length, 2, 'R2-A05: 恢复干净收起详情不弹离开确认');
          assert.strictEqual(detailsLayout(a05Mount.tree).props['data-details-open'], undefined, 'R2-A05: 收起详情成功');
        } finally {
          unsubA05();
          a05Mount.unmount();
        }
      }

      // 14) R2-A11：约束正常的已保存方案（scenario_readonly）或已放弃草稿（draft_closed）查看工序详情，
      //     只读说明以中性提示渲染且页面内不存在任何 data-issue-severity="blocker" “冲突”标签；真实 task.issues 仍正常显示 blocker/warning。
      {
        const noopCmds = { busy: false, blocked: false, unconfirmed: false, error: null, clearRejection() {}, execute: async () => true, replay: async () => true };
        const mountDetailFor = async (data, taskRef) => {
          let setSel = null;
          const Host = props => {
            const [sel, setS] = w.React.useState(null);
            setSel = setS;
            return w.React.createElement(TrialDetailsWithSession, { ...props, selected: sel });
          };
          const m = h.mount(Host, {
            data, commands: noopCmds, basis: { usable: () => true },
            onSelect() {}, onRecheck: async () => true,
            guardOwner: 'r2-a11', inspectFocus: { current: null }, onCollapse() {},
          });
          await m.settle();
          setSel(taskRef);
          await m.settle();
          return m;
        };
        // ① 已保存方案（约束正常，edit_context.blocked_reasons 为 scenario_readonly）
        const cleanScenarioTask = mkTask(h.reference(141), op1, 10, [], {
          edit_context: { can_change: false, blocked_reasons: [{ code: 'scenario_readonly', message: '已保存的试调方案不能调整工序；如需继续调整，请从此方案另起草稿。' }] },
        });
        const cleanScenarioMount = await mountDetailFor(mkSavedScenario({
          name: '只读方案',
          validation: { constraints_status: 'valid', issues: [] }, tasks: [cleanScenarioTask],
        }), cleanScenarioTask.task_ref);
        try {
          const reasonBox = h.walk(cleanScenarioMount.tree).find(n => n.props && n.props.className === 'tt-edit-reasons');
          assert(reasonBox && visible(reasonBox).includes('已保存的试调方案不能调整工序'), 'R2-A11: scenario_readonly 以中性提示区渲染');
          assert(h.walk(reasonBox).some(n => n.type === 'p' && n.props.className === 'tt-notice'), 'R2-A11: 只读说明使用 .tt-notice 中性提示');
          assert.strictEqual(h.walk(cleanScenarioMount.tree).filter(n => n.props && n.props['data-issue-severity'] === 'blocker').length, 0,
            'R2-A11: 约束正常的已保存方案不得出现 data-issue-severity="blocker"');
          assert(!visible(cleanScenarioMount.tree).includes('冲突'), 'R2-A11: 约束正常的已保存方案不得出现误标“冲突”标签');
          assert.strictEqual(button(cleanScenarioMount.tree, '调整此工序').props.disabled, true, 'R2-A11: 只读方案禁用调整按钮');
        } finally {
          cleanScenarioMount.unmount();
        }
        // ② 已放弃草稿（约束正常，后端真实返回只读 write_context 与任务行 draft_closed 原因）
        const cleanClosedTask = mkTask(h.reference(142), op1, 10, [], {
          edit_context: { can_change: false, blocked_reasons: [{ code: 'draft_closed', message: '已放弃的试调草稿不能调整工序。' }] },
        });
        const cleanClosedMount = await mountDetailFor({
          ...wsDraft, status: 'discarded',
          write_context: {
            write_token: null, expires_at: null,
            capabilities: { 'trial.save': false, 'trial.discard': false, 'trial.change': false },
            blocked_reasons: [{ code: 'draft_closed', message: '该草稿已明确放弃，只能读取原记录。' }],
          },
          resources: readonlyResources,
          validation: { constraints_status: 'valid', issues: [] }, tasks: [cleanClosedTask],
        }, cleanClosedTask.task_ref);
        try {
          const reasonBox = h.walk(cleanClosedMount.tree).find(n => n.props && n.props.className === 'tt-edit-reasons');
          assert(reasonBox && visible(reasonBox).includes('已放弃的试调草稿不能调整工序'), 'R2-A11: draft_closed 以中性提示区渲染');
          assert.strictEqual(h.walk(cleanClosedMount.tree).filter(n => n.props && n.props['data-issue-severity'] === 'blocker').length, 0,
            'R2-A11: 约束正常的已放弃草稿不得出现 data-issue-severity="blocker"');
          assert(!visible(cleanClosedMount.tree).includes('冲突'), 'R2-A11: 约束正常的已放弃草稿不得出现误标“冲突”标签');
        } finally {
          cleanClosedMount.unmount();
        }
        // ③ 带真实 task.issues（1 条 blocker + 1 条 warning）的已保存方案：只读提示仍中性，真实 issues 正常渲染 blocker/warning。
        //    这道工序原排在不重排时段（08:00 至 12:00）之后，试调里提前进时段，与时段内原样保留的另一批工序同台设备重叠；那道工序由另一位已授权员工做，人员不重叠。
        const mixedRef = h.reference(143), partnerRef = h.reference(144), partnerBatch = h.reference(145), o3 = h.reference(146);
        const readonlyEdit = { edit_context: { can_change: false, blocked_reasons: [{ code: 'scenario_readonly', message: '已保存的试调方案不能调整工序。' }] } };
        const overlapIssue = { severity: 'blocker', code: 'machine_overlap', task_ref: mixedRef, related_task_ref: partnerRef, message: '设备安排重叠。' };
        const mixedIssuesTask = mkTask(mixedRef, op1, 10, [
          overlapIssue,
          { severity: 'warning', code: 'hold_window_override', task_ref: mixedRef, message: '这道工序被调进了本次试调的不重排时段（2026-10-10 08:00 至 2026-10-10 12:00），请确认现场能接上。' },
        ], { ...readonlyEdit, start: '2026-10-10T09:00:00', end: '2026-10-10T12:00:00', changed: true, change_kind: 'trial_edit',
          original: { row_ref: sourceRowOf(mixedRef), machine_ref: m1, operator_ref: o1, machine_label: '合格车床', operator_label: '合格员工', start: '2026-10-10T12:00:00', end: '2026-10-10T15:00:00' } });
        const overlapPartner = mkTask(partnerRef, h.reference(147), 10, [overlapIssue], { ...readonlyEdit,
          batch_ref: partnerBatch, batch_id: 'B-7', part_no: 'P-7', part_name: '零件七', operator_ref: o3, operator_label: '合格员工乙',
          original: { row_ref: sourceRowOf(partnerRef), machine_ref: m1, operator_ref: o3, machine_label: '合格车床', operator_label: '合格员工乙', start: '2026-10-10T08:00:00', end: '2026-10-10T11:00:00' } });
        const mixedMount = await mountDetailFor(mkSavedScenario({
          name: '含约束方案',
          resources: { ...readonlyResources, operators: [...readonlyResources.operators, { ref: o3, business_code: 'O3', label: '合格员工乙', status: 'active' }],
            authorizations: [...readonlyResources.authorizations, { machine_ref: m1, operator_ref: o3 }] },
          validation: { constraints_status: 'blocked', issues: mixedIssuesTask.issues }, tasks: [mixedIssuesTask, overlapPartner],
        }), mixedIssuesTask.task_ref);
        try {
          const blockers = h.walk(mixedMount.tree).filter(n => n.props && n.props['data-issue-severity'] === 'blocker');
          const warnings = h.walk(mixedMount.tree).filter(n => n.props && n.props['data-issue-severity'] === 'warning');
          assert.strictEqual(blockers.length, 1, 'R2-A11: 真实 blocker 正常显示（只读说明不混入 blocker）');
          assert.strictEqual(warnings.length, 1, 'R2-A11: 真实 warning 正常显示');
          assert.strictEqual(visible(blockers[0]), '冲突');
          assert.strictEqual(visible(warnings[0]), '提示');
          const reasonBox = h.walk(mixedMount.tree).find(n => n.props && n.props.className === 'tt-edit-reasons');
          assert(reasonBox && h.walk(reasonBox).every(n => !n.props || !n.props['data-issue-severity']), 'R2-A11: 只读说明区不包含任何 severity 标签');
        } finally {
          mixedMount.unmount();
        }
      }

      // 15) R2-A06：草稿 A（计划 P1）切换到草稿 B（计划 P2），在 B 首次读取挂起或返回 503 期间顶栏「返回方案」禁用且发 0 次导航，
      //     独立的「返回历史走势」仍可用；试调方案派生的草稿与方案顶栏 <details> 同时分列「原来源 / 原来源编号」与「根来源 / 根来源编号」。
      {
        h.setStub('TrialGantt.jsx', Object.assign(() => null, { resourceNames: () => r => r, drawableResourceLanes: () => ({ batch: new Set(), machine: new Set(), operator: new Set() }) }));
        const c1 = h.reference(151), s2 = h.reference(152);
        const draftA = {
          ...wsDraft, draft_ref: d1, base: { plan_ref: p1 },
          base_identity: { kind: 'official', plan_ref: p1, version: 1, display_name: '正式采用方案' },
          baseline: { plan_ref: p1, version: 1 }, derivation: null,
        };
        const draftB = {
          ...wsDraft, draft_ref: d2, base: { scenario_ref: s1 },
          base_identity: { kind: 'official', plan_ref: p2, version: 2, display_name: '正式采用方案' },
          baseline: { plan_ref: p2, version: 2 },
          derivation: { kind: 'trial_scenario', from: s1, from_name: '方案甲', carried: 1, skipped: [] },
        };
        const derivedCandScenario = mkSavedScenario({
          draft_ref: d2, scenario_ref: s2, name: '派生候选方案',
          base: { scenario_ref: s1 },
          base_identity: { kind: 'candidate', candidate_ref: c1, version: null, display_name: '候选方案一号' },
          baseline: { plan_ref: p2, version: 2 },
          derivation: { kind: 'trial_scenario', from: s1, from_name: '方案甲', carried: 1, skipped: [] },
        });
        let draftBMode = 'pending', resolveDraftB = null;
        const a06NavCalls = [];
        h.serve({
          'GET /api/workbench/v1/trial/drafts': () => h.route.envelope({
            items: [
              { draft_ref: d1, display_name: '草稿 A', base_display_name: '正式计划 v1', status: 'editing', task_count: 2, scenario_count: 0, latest_saved_at: null, updated_at: '2026-10-10T08:00:00', local_operator: '王工', open_target: { kind: 'draft', draft_ref: d1 }, detail_target: '/api/workbench/v1/trial/drafts/' + d1 },
              { draft_ref: d2, display_name: '草稿 B', base_display_name: '正式计划 v2', status: 'editing', task_count: 2, scenario_count: 0, latest_saved_at: null, updated_at: '2026-10-10T09:00:00', local_operator: '王工', open_target: { kind: 'draft', draft_ref: d2 }, detail_target: '/api/workbench/v1/trial/drafts/' + d2 },
            ],
            page: { number: 1, size: 20, total: 2, pages: 1 },
          }, { snapshot_ref: 'D'.repeat(32), as_of: '2026-10-10T09:00:00' }),
          'GET /api/workbench/v1/trial/drafts/*': call => {
            if (call.path.endsWith('/' + d1)) {
              return h.route.envelope(draftA, { snapshot_ref: 'A'.repeat(32), as_of: '2026-10-10T09:00:00' });
            }
            if (draftBMode === 'pending') {
              return new Promise(resolve => { resolveDraftB = resolve; });
            }
            if (draftBMode === '503') {
              return h.route.json(h.route.failure('server_busy', '系统正忙，请稍后重试。', { retryable: true }), 503);
            }
            return h.route.envelope(draftB, { snapshot_ref: 'B'.repeat(32), as_of: '2026-10-10T09:05:00' });
          },
          'GET /api/workbench/v1/trial/scenarios/*': () => h.route.envelope(derivedCandScenario, { snapshot_ref: 'C'.repeat(32), as_of: '2026-10-10T09:10:00' }),
        });
        const historyBack = { view: 'analysis', context: { source: 'run_history', history_topic: 'decision_history' } };
        const a06Mount = h.mount(TrialWorkspaceSession, {
          initialTarget: { draft_ref: d1, return_to: historyBack },
          onNavigate: (view, ctx) => a06NavCalls.push({ view, ctx }),
          onTargetChange() {}, renderAdoption: () => null,
        });
        try {
          await a06Mount.settle();
          assert.strictEqual(button(a06Mount.tree, '返回方案').props.disabled, false, 'R2-A06: 草稿 A 就绪时返回方案可用');
          // 展开列表并切换到草稿 B（首次读取挂起）
          click(button(a06Mount.tree, '草稿 / 试调方案列表'));
          await a06Mount.settle();
          const openBtns = h.walk(a06Mount.tree).filter(n => n.type === 'button' && visible(n) === '打开');
          assert.strictEqual(openBtns.length, 2, 'R2-A06: 目录露出草稿 A 与 B');
          click(openBtns[1]);
          await a06Mount.settle();
          assert.strictEqual(workspaceNode(a06Mount.tree).props['data-open-ref'], d2, 'R2-A06: 已切换到草稿 B');
          const domClick = node => { if (!node.props.disabled) click(node); };
          const backPending = button(a06Mount.tree, '返回方案');
          assert.strictEqual(backPending.props.disabled, true, 'R2-A06: 草稿 B 首次读取挂起期间「返回方案」必须禁用');
          assert.strictEqual(backPending.props['data-wb-disabled-reason'], '正在读取当前试调来源，请稍候或从列表切换');
          domClick(backPending);
          assert.strictEqual(a06NavCalls.length, 0, 'R2-A06: 挂起期间点返回方案发 0 次导航，绝不跳回 P1');
          const histPending = button(a06Mount.tree, '返回历史走势');
          assert(!histPending.props.disabled, 'R2-A06: 挂起期间独立的「返回历史走势」仍可用');
          domClick(histPending);
          assert.strictEqual(a06NavCalls.length, 1);
          assert.strictEqual(a06NavCalls[0].ctx.source, 'run_history', 'R2-A06: 挂起期间返回历史走势照常导航');
          // 令挂起请求返回 503 失败
          a06NavCalls.length = 0;
          resolveDraftB(h.route.json(h.route.failure('server_busy', '系统正忙，请稍后重试。', { retryable: true }), 503));
          await a06Mount.settle();
          const back503 = button(a06Mount.tree, '返回方案');
          assert.strictEqual(back503.props.disabled, true, 'R2-A06: 草稿 B 首次读取 503 失败期间「返回方案」仍必须禁用');
          assert.strictEqual(back503.props['data-wb-disabled-reason'], '当前试调来源读取失败，请刷新重试或从列表切换');
          domClick(back503);
          assert.strictEqual(a06NavCalls.length, 0, 'R2-A06: 503 失败期间点返回方案发 0 次导航，绝不跳回 P1');
          const hist503 = button(a06Mount.tree, '返回历史走势');
          assert(!hist503.props.disabled, 'R2-A06: 503 失败期间独立的「返回历史走势」仍可用');
          domClick(hist503);
          assert.strictEqual(a06NavCalls.length, 1);
          assert.strictEqual(a06NavCalls[0].ctx.source, 'run_history');
          // 刷新成功后草稿 B 加载完成：返回方案跳 P2，且顶栏 <details> 同时分列原来源/原来源编号与根来源/根来源编号
          a06NavCalls.length = 0;
          draftBMode = 'ok';
          click(button(a06Mount.tree, '刷新'));
          await a06Mount.settle();
          assert.strictEqual(button(a06Mount.tree, '返回方案').props.disabled, false, 'R2-A06: 草稿 B 加载成功后返回方案恢复可用');
          click(button(a06Mount.tree, '返回方案'));
          assert.strictEqual(a06NavCalls.length, 1);
          assert.strictEqual(a06NavCalls[0].ctx.plan_ref, p2, 'R2-A06: 草稿 B 加载完成后返回方案指向根计划 P2');
          const dlPairs = root => new Map(
            h.walk(root)
              .filter(n => n.type === 'div' && Array.isArray(n.children) && n.children.some(c => c && c.type === 'dt') && n.children.some(c => c && c.type === 'dd'))
              .map(n => [visible(n.children.find(c => c && c.type === 'dt')), visible(n.children.find(c => c && c.type === 'dd'))])
          );
          const headerDetails = h.walk(a06Mount.tree).find(n => n.type === 'details' && n.props.className && n.props.className.includes('tt-refs'));
          const draftFacts = dlPairs(headerDetails);
          assert(draftFacts.get('原来源') && draftFacts.get('原来源').includes('基于试调方案《方案甲》'), 'R2-A06: 派生草稿顶栏显示原来源: ' + JSON.stringify([...draftFacts]));
          assert(draftFacts.get('根来源') && draftFacts.get('根来源').includes('正式采用方案'), 'R2-A06: 派生草稿顶栏显示根来源: ' + JSON.stringify([...draftFacts]));
          assert.strictEqual(draftFacts.get('原来源编号'), s1, 'R2-A06: 派生草稿顶栏显示原来源编号');
          assert.strictEqual(draftFacts.get('根来源编号'), p2, 'R2-A06: 派生草稿顶栏显示根来源编号');
        } finally {
          a06Mount.unmount();
        }
        // 派生已保存试调方案（候选根）顶栏 <details> 同样清晰分列原来源/原来源编号与根来源/根来源编号
        const a06ScenMount = h.mount(TrialWorkspaceSession, {
          initialTarget: { scenario_ref: s2 }, onNavigate() {}, onTargetChange() {}, renderAdoption: () => null,
        });
        try {
          await a06ScenMount.settle();
          const dlPairsScen = root => new Map(
            h.walk(root)
              .filter(n => n.type === 'div' && Array.isArray(n.children) && n.children.some(c => c && c.type === 'dt') && n.children.some(c => c && c.type === 'dd'))
              .map(n => [visible(n.children.find(c => c && c.type === 'dt')), visible(n.children.find(c => c && c.type === 'dd'))])
          );
          const scenDetails = h.walk(a06ScenMount.tree).find(n => n.type === 'details' && n.props.className && n.props.className.includes('tt-refs'));
          const scenFacts = dlPairsScen(scenDetails);
          assert(scenFacts.get('原来源') && scenFacts.get('原来源').includes('基于试调方案《方案甲》'), 'R2-A06: 派生方案顶栏显示原来源: ' + JSON.stringify([...scenFacts]));
          assert(scenFacts.get('根来源') && scenFacts.get('根来源').includes('候选方案一号'), 'R2-A06: 派生方案顶栏显示根来源: ' + JSON.stringify([...scenFacts]));
          assert.strictEqual(scenFacts.get('原来源编号'), s1, 'R2-A06: 派生方案顶栏显示原来源编号');
          assert.strictEqual(scenFacts.get('根来源编号'), c1, 'R2-A06: 派生方案顶栏显示根来源编号');
        } finally {
          a06ScenMount.unmount();
        }
      }

      // 16) R2-A07 + R3-05 + R4 A06/A07/Non-A #15：一步采用窗正交闭环（含真实基线推进、已确收同键重放 replayed:true vs 未落库升版 stale_write、
      //     A06 升版新预检 503 撤旧绿灯/旧账单且留重放 vs 权威红灯 200 释放旧键、A07 discarded 三字段禁用且零脏确认关窗）。
      {
        h.setStub('TrialGantt.jsx', Object.assign(() => null, { resourceNames: () => r => r, drawableResourceLanes: () => ({ batch: new Set(), machine: new Set(), operator: new Set() }) }));
        const prevA07Crypto = w.crypto;
        let a07KeySeed = 0x10;
        w.crypto = {
          getRandomValues: bytes => {
            a07KeySeed = (a07KeySeed + 1) & 0xff;
            bytes.fill(a07KeySeed || 1);
            return bytes;
          },
        };
        const a07Expiry = () => new Date(Date.now() + 15 * 60 * 1000).toISOString();
        const d3 = h.reference(153), d4 = h.reference(154), p3 = h.reference(155);
        const planByVersion = { 1: p1, 2: p2, 3: p3 };
        let officialVersion = 1;
        let a07GetMode = 'rev1', a07PreviewMode = 'ok', a07AdoptMode = '409', a07GetCount = 0;
        let a07ActiveDraftRef = d1, a07BaselineVersion = 1;
        let a07LastIssuedToken = null, a07LastIssuedRev = null;
        let a07DeferredPreview = null;
        const a07PreviewBodies = [], a07AdoptBodies = [];
        const a07CommittedByKey = new Map();
        const currentRevOf = () => ({ rev1: 1, rev2: 2, rev3: 3, rev4: 4, rev5: 5, discarded: 5 }[a07GetMode]);
        h.serve({
          'GET /api/workbench/v1/trial/drafts/*': () => {
            a07GetCount += 1;
            if (a07GetMode === '503') {
              return h.route.json(h.route.failure('server_busy', '草稿服务暂时不可用。', { retryable: true }), 503);
            }
            const rev = currentRevOf();
            const status = a07GetMode === 'discarded' ? 'discarded' : 'editing';
            const basePlanRef = planByVersion[a07BaselineVersion];
            return h.route.envelope({
              ...wsDraft,
              draft_ref: a07ActiveDraftRef,
              revision: rev,
              status,
              base: { plan_ref: basePlanRef },
              base_identity: { kind: 'official', plan_ref: basePlanRef, version: a07BaselineVersion, display_name: '正式采用方案' },
              baseline: { plan_ref: basePlanRef, version: a07BaselineVersion },
              resources: status === 'editing' ? resources : readonlyResources,
              write_context: status === 'editing'
                ? { write_token: 'D'.repeat(32), expires_at: a07Expiry(), capabilities: { 'trial.save': true, 'trial.discard': true, 'trial.change': true }, blocked_reasons: [] }
                : { write_token: null, expires_at: null, capabilities: { 'trial.save': false, 'trial.discard': false, 'trial.change': false },
                    blocked_reasons: [{ code: 'draft_closed', message: '该草稿已明确放弃，只能读取原记录。' }] },
            }, { snapshot_ref: 'S'.repeat(32), as_of: '2026-10-10T09:00:00' });
          },
          'POST /api/workbench/v1/trial/drafts/*/save-and-adopt-preview': call => {
            a07PreviewBodies.push(JSON.parse(JSON.stringify(call.body)));
            if (a07PreviewMode === 'deferred') {
              a07DeferredPreview = h.route.deferred();
              return a07DeferredPreview.promise;
            }
            if (a07PreviewMode === '503') {
              return h.route.json(h.route.failure('server_busy', '预检服务暂时不可用，请稍后重试。', { retryable: true }), 503);
            }
            if (a07PreviewMode === 'draft_closed') {
              return h.route.envelope({
                draft_ref: a07ActiveDraftRef,
                validation: { status: 'blocked', can_adopt: false, issues: [{ code: 'draft_closed', message: '该草稿已明确放弃，只能读取原记录。' }] },
                write_context: { write_token: null, expires_at: null, capabilities: { 'trial.save_and_adopt': false },
                  blocked_reasons: [{ code: 'draft_closed', message: '该草稿已明确放弃，只能读取原记录。' }] },
              }, { as_of: '2026-10-10T09:00:00' });
            }
            if (a07PreviewMode === 'red_source_changed') {
              return h.route.envelope({
                draft_ref: a07ActiveDraftRef,
                validation: { status: 'blocked', can_adopt: false, issues: [{ code: 'source_changed', message: '现场排产资料已变更，请先刷新草稿。' }] },
                write_context: { write_token: null, expires_at: null, capabilities: { 'trial.save_and_adopt': false },
                  blocked_reasons: [{ code: 'source_changed', message: '现场排产资料已变更，请先刷新草稿。' }] },
              }, { as_of: '2026-10-10T09:00:00' });
            }
            if (a07PreviewMode === '409') {
              return h.route.json(h.route.failure('stale_write', '试调草稿已更新，请重新核对。'), 409);
            }
            if (a07BaselineVersion !== officialVersion) {
              return h.route.envelope({
                draft_ref: a07ActiveDraftRef,
                validation: { status: 'blocked', can_adopt: false, issues: [{ code: 'snapshot_stale', message: '正式计划已更新，请按最新现场刷新草稿。' }] },
                write_context: { write_token: null, expires_at: null, capabilities: { 'trial.save_and_adopt': false },
                  blocked_reasons: [{ code: 'snapshot_stale', message: '正式计划已更新，请按最新现场刷新草稿。' }] },
              }, { as_of: '2026-10-10T09:00:00' });
            }
            const issuedToken = ('T' + String(a07PreviewBodies.length)).padEnd(32, '0');
            a07LastIssuedToken = issuedToken;
            a07LastIssuedRev = call.body.expected_revision;
            const impactSummary = call.body.expected_revision === 2
              ? { red: 2, orange: 0, yellow: 0, green: 0, neutral: 0 }
              : { red: 0, orange: 0, yellow: 0, green: 1, neutral: 1 };
            return h.route.envelope({
              draft_ref: a07ActiveDraftRef,
              baseline: { plan_ref: planByVersion[a07BaselineVersion], version: a07BaselineVersion },
              task_count: 2,
              validation: { status: 'valid', can_adopt: true, issues: [] },
              impact_summary: impactSummary,
              write_context: { write_token: issuedToken, expires_at: a07Expiry(), capabilities: { 'trial.save_and_adopt': true } },
            }, { as_of: '2026-10-10T09:00:00' });
          },
          'POST /api/workbench/v1/trial/drafts/*/save-and-adopt': call => {
            a07AdoptBodies.push(JSON.parse(JSON.stringify(call.body)));
            const existing = a07CommittedByKey.get(call.body.request_key);
            if (existing) {
              return { ...existing, replayed: true };
            }
            if (a07AdoptMode === '409') {
              return h.route.json(h.route.failure('stale_write', '试调草稿已变化，请重新预检后再保存并采用。'), 409);
            }
            if (a07AdoptMode === '503_unlanded') {
              return h.route.json(h.route.failure('server_busy', '系统正忙，结果尚未确认。', { retryable: true }), 503);
            }
            if (a07AdoptMode === '503_landed') {
              officialVersion += 1;
              const nextPlanRef = planByVersion[officialVersion];
              const receipt = {
                ok: true, schema_version: 1, result: 'committed', receipt_ref: ('e' + String(officialVersion)).padEnd(32, '0'), replayed: false, warnings: [],
                data: { scenario_ref: s1, scenario_name: call.body.input.name, official_plan: { plan_ref: nextPlanRef, version: officialVersion }, row_count: 2 },
              };
              a07CommittedByKey.set(call.body.request_key, receipt);
              return h.route.json(h.route.failure('server_busy', '系统正忙，结果尚未确认。', { retryable: true }), 503);
            }
            if (a07BaselineVersion !== officialVersion || call.body.write_token !== a07LastIssuedToken || currentRevOf() !== a07LastIssuedRev) {
              return h.route.json(h.route.failure('stale_write', '试调草稿或正式计划已变化，原请求未落库，请重新预检。'), 409);
            }
            officialVersion += 1;
            const nextPlanRef = planByVersion[officialVersion];
            const receipt = {
              ok: true, schema_version: 1, result: 'committed', receipt_ref: ('e' + String(officialVersion)).padEnd(32, '0'), replayed: false, warnings: [],
              data: { scenario_ref: s1, scenario_name: call.body.input.name, official_plan: { plan_ref: nextPlanRef, version: officialVersion }, row_count: 2 },
            };
            a07CommittedByKey.set(call.body.request_key, receipt);
            return receipt;
          },
        });
        const a07Prompts = [];
        const unsubA07 = WorkbenchGuards.subscribe(p => { if (p) a07Prompts.push(p); });
        const mountAdoptDraft = draftRef => h.mount(TrialWorkspaceSession, {
          initialTarget: { draft_ref: draftRef }, onNavigate() {}, onTargetChange() {},
          renderAdoption: props => w.React.createElement(TrialAdoptionAction, props),
        });
        const inputsOf = mount => ({
          name: () => h.walk(mount.tree).find(n => n.type === 'input' && n.props['aria-label'] === '试调方案名称'),
          reason: () => h.walk(mount.tree).find(n => n.type === 'textarea'),
          operator: () => h.walk(mount.tree).find(n => n.type === 'input' && n.props['aria-label'] !== '试调方案名称'),
        });
        try {
          // 第一段：基线 v1 草稿 d1 — 409 重读、503 已落库未决、A06 升版新预检 503 撤旧绿灯/旧账单且留重放、409 预检、同键重放 replayed:true 找回 v2 回执
          const a07Mount = mountAdoptDraft(d1);
          const { name: nameInput, reason: reasonInput, operator: operatorInput } = inputsOf(a07Mount);
          try {
            await a07Mount.settle();
            click(button(a07Mount.tree, '保存并正式采用'));
            await a07Mount.settle();
            assert.deepStrictEqual(a07PreviewBodies, [{ expected_revision: 1 }]);
            nameInput().props.onChange({ target: { value: '方案丁' } });
            await a07Mount.settle();
            reasonInput().props.onChange({ target: { value: '首次填写原因' } });
            await a07Mount.settle();
            operatorInput().props.onChange({ target: { value: '王工' } });
            await a07Mount.settle();
            // 提交遇 409 stale_write，随后修改窗内名称/原因/经办人不丢失重读标记
            click(button(a07Mount.tree, '确认保存并采用'));
            await a07Mount.settle();
            assert.strictEqual(a07AdoptBodies.length, 1);
            nameInput().props.onChange({ target: { value: '方案丁改' } });
            await a07Mount.settle();
            reasonInput().props.onChange({ target: { value: '修改后原因' } });
            await a07Mount.settle();
            operatorInput().props.onChange({ target: { value: '李工' } });
            await a07Mount.settle();
            // ②a 点「重新预检」触发父 GET 返回 503：不盲发旧修订 POST，保留弹窗与已填表单，可再次点击重试
            const getsBefore503 = a07GetCount, previewsBefore503 = a07PreviewBodies.length;
            a07GetMode = '503';
            click(button(a07Mount.tree, '重新预检'));
            await a07Mount.settle();
            assert.strictEqual(a07GetCount, getsBefore503 + 1, 'R2-A07②a: 修改表单后重读标记未丢，点重新预检先触发父草稿重读');
            assert.strictEqual(a07PreviewBodies.length, previewsBefore503, 'R2-A07②a: 父 GET 503 失败后绝不盲发旧修订 POST 预检');
            assert.strictEqual(nameInput().props.value, '方案丁改', 'R2-A07②a: 保留已填名称');
            assert.strictEqual(reasonInput().props.value, '修改后原因', 'R2-A07②a: 保留已填原因');
            assert.strictEqual(operatorInput().props.value, '李工', 'R2-A07②a: 保留已填经办人');
            assert.strictEqual(button(a07Mount.tree, '重新预检').props.disabled, false, 'R2-A07②a: 父 GET 503 后重新预检仍可再次点击重试');
            // ②b 再次点「重新预检」，父 GET 成功升至 revision=2：保留已填表单并以 expected_revision=2 签回新票（带 rev2 特征账单「新增超期 2 批」）
            a07GetMode = 'rev2';
            click(button(a07Mount.tree, '重新预检'));
            await a07Mount.settle();
            assert.deepStrictEqual(a07PreviewBodies.at(-1), { expected_revision: 2 }, 'R2-A07②b: 父 GET 升至新修订后以 expected_revision=2 签回新票');
            assert(visible(a07Mount.tree).includes('新增超期 2 批'), 'A06 前置: rev2 预检已展示修订 2 影响账单');
            assert.strictEqual(nameInput().props.value, '方案丁改', 'R2-A07②b: 升级新修订后保留已填名称');
            assert.strictEqual(reasonInput().props.value, '修改后原因', 'R2-A07②b: 升级新修订后保留已填原因');
            assert.strictEqual(operatorInput().props.value, '李工', 'R2-A07②b: 升级新修订后保留已填经办人');
            assert.strictEqual(button(a07Mount.tree, '确认保存并采用').props.disabled, false, 'R2-A07②b: 签回新票后恢复可确认');

            // ③a R3-05：修订 2 提交遇 503（服务端已落库生成 v2，仅回执丢失）进入未决态
            a07AdoptMode = '503_landed';
            click(button(a07Mount.tree, '确认保存并采用'));
            await a07Mount.settle();
            const frozenAdoptBody = a07AdoptBodies.at(-1);
            assert(button(a07Mount.tree, '重试核对上次结果'), 'R3-05: 503 后进入未决采用态');
            // ③b 点「重新预检」弹且仅弹 1 次离开未决确认，取消时 0 GET / 0 POST，原冻结键与 rev2 展示保持
            const getsBeforeCancel = a07GetCount, previewsBeforeCancel = a07PreviewBodies.length, promptsBeforeCancel = a07Prompts.length;
            a07GetMode = 'rev3';
            click(button(a07Mount.tree, '重新预检'));
            await a07Mount.settle();
            assert.strictEqual(a07Prompts.length, promptsBeforeCancel + 1, 'R3-05: 未决态点重新预检必须先弹且仅弹 1 次离开未决确认');
            WorkbenchGuards.resolvePrompt(a07Prompts.at(-1).id, false);
            await a07Mount.settle();
            assert.strictEqual(a07GetCount, getsBeforeCancel, 'R3-05: 取消离开未决确认时 0 次父草稿 GET');
            assert.strictEqual(a07PreviewBodies.length, previewsBeforeCancel, 'R3-05: 取消离开未决确认时 0 次预检 POST');
            assert(button(a07Mount.tree, '重试核对上次结果'), 'R3-05: 取消后原未决冻结键保持未决可重放');
            // ③c 确认后父草稿 GET 遇 503 失败：不发旧修订预检 POST，保留原冻结键与已填表单
            const getsBeforeParent503 = a07GetCount, previewsBeforeParent503 = a07PreviewBodies.length, promptsBeforeParent503 = a07Prompts.length;
            a07GetMode = '503';
            click(button(a07Mount.tree, '重新预检'));
            await a07Mount.settle();
            assert.strictEqual(a07Prompts.length, promptsBeforeParent503 + 1, 'R3-05: 父 GET 失败分支弹且仅弹 1 次离开确认');
            WorkbenchGuards.resolvePrompt(a07Prompts.at(-1).id, true);
            await a07Mount.settle();
            assert.strictEqual(a07Prompts.length, promptsBeforeParent503 + 1, 'R3-05: 确认后不得出现二次离开弹窗');
            assert.strictEqual(a07GetCount, getsBeforeParent503 + 1, 'R3-05: 确认后触发 1 次父草稿 GET');
            assert.strictEqual(a07PreviewBodies.length, previewsBeforeParent503, 'R3-05: 父 GET 503 失败时不盲发旧 expected_revision:2 预检');
            assert(button(a07Mount.tree, '重试核对上次结果'), 'R3-05: 父 GET 失败后原未决冻结键仍保持未决');
            assert.strictEqual(nameInput().props.value, '方案丁改', 'R3-05: 父 GET 失败后保留名称');
            assert.strictEqual(reasonInput().props.value, '修改后原因', 'R3-05: 父 GET 失败后保留原因');
            assert.strictEqual(operatorInput().props.value, '李工', 'R3-05: 父 GET 失败后保留经办人');
            // A06 核心场景：父 GET 成功升至修订 3，但修订 3 预检返回 503 -> 立即撤下修订 2 旧绿灯与「新增超期 2 批」旧账单，同时保留原冻结命令可重放！
            const getsBeforeA06 = a07GetCount, previewsBeforeA06 = a07PreviewBodies.length, promptsBeforeA06 = a07Prompts.length;
            a07GetMode = 'rev3';
            a07PreviewMode = '503';
            click(button(a07Mount.tree, '重新预检'));
            await a07Mount.settle();
            assert.strictEqual(a07Prompts.length, promptsBeforeA06 + 1, 'A06: 升版新预检 503 分支弹且仅弹 1 次离开确认');
            WorkbenchGuards.resolvePrompt(a07Prompts.at(-1).id, true);
            await a07Mount.settle();
            assert.strictEqual(a07GetCount, getsBeforeA06 + 1, 'A06: 确认后触发 1 次父草稿 GET 拉回修订 3');
            assert.strictEqual(a07PreviewBodies.length, previewsBeforeA06 + 1, 'A06: 拉回修订 3 后发起 1 次预检');
            assert.deepStrictEqual(a07PreviewBodies.at(-1), { expected_revision: 3 }, 'A06: 新预检携带 expected_revision: 3');
            const a06DialogText = visible(a07Mount.tree);
            assert(a06DialogText.includes('预检服务暂时不可用，请稍后重试。'), 'A06: 弹窗显示新预检 503 错误: ' + a06DialogText);
            assert(!a06DialogText.includes('本次采用预检已通过'), 'A06: 修订 3 预检 503 绝不得残留修订 2 绿灯提示: ' + a06DialogText);
            assert(!a06DialogText.includes('新增超期 2 批'), 'A06: 修订 3 预检 503 绝不得残留修订 2 旧影响账单: ' + a06DialogText);
            assert(a06DialogText.includes('上次采用请求结果尚未确认，请点击「重试核对上次结果」按原请求继续核对。'), 'A06/R7-A7: 未决态显示未决核对状态提示: ' + a06DialogText);
            assert(button(a07Mount.tree, '重试核对上次结果'), 'A06: 修订 3 预检 503 仍保留原冻结命令供 replay()');
            // ③d 再次点「重新预检」确认：父 GET 拉回修订 3，带 expected_revision: 3 预检遇 409 stale_write -> 原冻结键仍保持未决，且下次重检必重跑父 GET
            const getsBefore409 = a07GetCount, previewsBefore409 = a07PreviewBodies.length, promptsBefore409 = a07Prompts.length;
            a07PreviewMode = '409';
            click(button(a07Mount.tree, '重新预检'));
            await a07Mount.settle();
            assert.strictEqual(a07Prompts.length, promptsBefore409 + 1, 'R3-05: 再次点重新预检弹且仅弹 1 次离开确认');
            WorkbenchGuards.resolvePrompt(a07Prompts.at(-1).id, true);
            await a07Mount.settle();
            assert.strictEqual(a07Prompts.length, promptsBefore409 + 1, 'R3-05: 确认后零二次弹窗');
            assert.strictEqual(a07GetCount, getsBefore409 + 1, 'R3-05: 确认后先触发 1 次父草稿 GET 拉回修订 3');
            assert.strictEqual(a07PreviewBodies.length, previewsBefore409 + 1, 'R3-05: 拉回修订 3 后发起 1 次预检');
            assert.deepStrictEqual(a07PreviewBodies.at(-1), { expected_revision: 3 }, 'R3-05: 预检必须带最新 expected_revision: 3');
            assert.strictEqual(button(a07Mount.tree, '确认保存并采用'), undefined, 'R7-A7: 未决态不存在确认保存并采用按钮');
            assert.strictEqual(button(a07Mount.tree, '重试核对上次结果').props.disabled, false, 'R3-05 / R7-A7: 未决态新预检遇 409 stale_write 仍保留唯一重放按钮可用');
            const getsBeforeRetryGet = a07GetCount, previewsBeforeRetryGet = a07PreviewBodies.length, promptsBeforeRetryGet = a07Prompts.length;
            a07GetMode = '503';
            click(button(a07Mount.tree, '重新预检'));
            await a07Mount.settle();
            assert.strictEqual(a07Prompts.length, promptsBeforeRetryGet + 1, 'R3-05: 409 失败后再次点重新预检仍先弹 1 次确认');
            WorkbenchGuards.resolvePrompt(a07Prompts.at(-1).id, true);
            await a07Mount.settle();
            assert.strictEqual(a07GetCount, getsBeforeRetryGet + 1, 'R3-05: 409 失败后再次重检必须重跑父草稿 GET');
            assert.strictEqual(a07PreviewBodies.length, previewsBeforeRetryGet, 'R3-05: 重跑父 GET 失败后不盲发旧修订 POST');
            // Non-A #15 路径 1：点「重试核对上次结果」精确新增 1 次 POST，请求包与冻结包完全相等，服务端按已落库同键返回 replayed:true 找回 v2 回执
            const adoptsBeforeLandedReplay = a07AdoptBodies.length;
            a07AdoptMode = 'ok';
            click(button(a07Mount.tree, '重试核对上次结果'));
            await a07Mount.settle();
            assert.strictEqual(a07AdoptBodies.length, adoptsBeforeLandedReplay + 1, 'Non-A #15: replay() 必须实际新增 1 次 save-and-adopt POST');
            assert.deepStrictEqual(a07AdoptBodies.at(-1), frozenAdoptBody, 'R3-05 / Non-A #15: 重试核对请求包必须与冻结包完全相等');
            assert(visible(a07Mount.tree).includes('已保存方案《方案丁改》并正式采用'), 'R3-05: 同键重放 replayed:true 成功找回回执');
            assert(visible(a07Mount.tree).includes('第 2 版'), 'Non-A #15: 找回已生成的第 2 版正式计划回执');
            click(button(a07Mount.tree, '完成'));
            await a07Mount.settle();
          } finally {
            a07Mount.unmount();
          }

          // 第二段：基于最新正式计划 v2 的新草稿 d3 — 验证首笔未落库且升版后的 replay() 返回 409 stale_write、
          //         A06 权威红灯 HTTP 200（无 baseline）展示 blocker 并释放旧键、以及 ③e 升至修订 4 绿灯解除未决并采用为 v3！
          a07ActiveDraftRef = d3;
          a07BaselineVersion = 2; // 与当前正式计划 officialVersion=2 一致
          a07GetMode = 'rev2';
          a07PreviewMode = 'ok';
          a07AdoptMode = '503_unlanded';
          const a07Mount2 = mountAdoptDraft(d3);
          const { name: nameInput2, reason: reasonInput2, operator: operatorInput2 } = inputsOf(a07Mount2);
          try {
            await a07Mount2.settle();
            click(button(a07Mount2.tree, '保存并正式采用'));
            await a07Mount2.settle();
            assert.deepStrictEqual(a07PreviewBodies.at(-1), { expected_revision: 2 });
            nameInput2().props.onChange({ target: { value: '方案未落库' } });
            await a07Mount2.settle();
            operatorInput2().props.onChange({ target: { value: '陈工' } });
            await a07Mount2.settle();
            click(button(a07Mount2.tree, '确认保存并采用'));
            await a07Mount2.settle();
            const frozenUnlandedBody = a07AdoptBodies.at(-1);
            assert(button(a07Mount2.tree, '重试核对上次结果'), 'Non-A #15: 首笔未落库 503 进入未决态');
            // 服务端草稿已推进到修订 3，原请求未落库：点「重试核对上次结果」新增 1 次完全相等的 POST，服务端返回 409 stale_write 结清未决态
            a07GetMode = 'rev3';
            a07AdoptMode = 'ok';
            const adoptsBeforeStaleReplay = a07AdoptBodies.length;
            click(button(a07Mount2.tree, '重试核对上次结果'));
            await a07Mount2.settle();
            assert.strictEqual(a07AdoptBodies.length, adoptsBeforeStaleReplay + 1, 'Non-A #15: 未落库升版后 replay() 必须新增 1 次 POST');
            assert.deepStrictEqual(a07AdoptBodies.at(-1), frozenUnlandedBody, 'Non-A #15: 未落库 replay() 请求包与冻结包完全相等');
            assert(!button(a07Mount2.tree, '重试核对上次结果'), 'Non-A #15: 服务端明确返回 409 stale_write 后解除未决态');
            assert(visible(a07Mount2.tree).includes('原请求未落库，请重新预检'), 'Non-A #15: 展示 409 stale_write 原因');

            // 重新预检拉回修订 3 绿票 -> 再次遇 503 未决 -> 先验证过时晚到红灯 200（期望修订 3 晚于当前修订 4）绝不误释旧键，
            // 再验证匹配当前修订的权威红灯 HTTP 200（无 baseline 字段）展示 blocker 并释放旧键！
            a07PreviewMode = 'ok';
            click(button(a07Mount2.tree, '重新预检'));
            await a07Mount2.settle();
            assert.deepStrictEqual(a07PreviewBodies.at(-1), { expected_revision: 3 });
            a07AdoptMode = '503_unlanded';
            click(button(a07Mount2.tree, '确认保存并采用'));
            await a07Mount2.settle();
            assert(button(a07Mount2.tree, '重试核对上次结果'), 'A06 红灯前置: 修订 3 503 进入未决态');
            // 晚到过时 200 保护：修订 3 预检在途时，外部刷新把草稿推进到修订 4，随后晚到的修订 3 红灯 200 绝不得误释旧未决键！
            a07PreviewMode = 'deferred';
            const promptsBeforeStale200 = a07Prompts.length;
            click(button(a07Mount2.tree, '重新预检'));
            await a07Mount2.settle();
            assert.strictEqual(a07Prompts.length, promptsBeforeStale200 + 1);
            WorkbenchGuards.resolvePrompt(a07Prompts.at(-1).id, true);
            await a07Mount2.settle();
            assert(a07DeferredPreview, 'A06 晚到保护: 修订 3 预检请求已在途');
            // 外部刷新页头把父草稿推进到修订 4
            a07GetMode = 'rev4';
            click(button(a07Mount2.tree, '刷新'));
            await a07Mount2.settle();
            a07DeferredPreview.resolve(h.route.envelope({
              draft_ref: a07ActiveDraftRef,
              validation: { status: 'blocked', can_adopt: false, issues: [{ code: 'source_changed', message: '过时修订 3 晚到红灯' }] },
              write_context: { write_token: null, expires_at: null, capabilities: { 'trial.save_and_adopt': false }, blocked_reasons: [] },
            }, { as_of: '2026-10-10T09:00:00' }));
            a07DeferredPreview = null;
            await a07Mount2.settle();
            assert(button(a07Mount2.tree, '重试核对上次结果'), 'A06 晚到保护: 修订 3 晚到红灯 200 绝不得误释放旧未决键');
            assert(!visible(a07Mount2.tree).includes('过时修订 3 晚到红灯'), 'A06 晚到保护: 过时修订 3 晚到红灯不得上屏');

            // 匹配当前修订（修订 4）的权威红灯 HTTP 200（无 baseline 字段）展示 blocker 并释放旧键！
            a07PreviewMode = 'red_source_changed';
            const promptsBeforeRed = a07Prompts.length;
            click(button(a07Mount2.tree, '重新预检'));
            await a07Mount2.settle();
            assert.strictEqual(a07Prompts.length, promptsBeforeRed + 1, 'A06 红灯: 点重新预检弹 1 次离开确认');
            WorkbenchGuards.resolvePrompt(a07Prompts.at(-1).id, true);
            await a07Mount2.settle();
            assert.deepStrictEqual(a07PreviewBodies.at(-1), { expected_revision: 4 });
            const redText = visible(a07Mount2.tree);
            assert(redText.includes('本次采用预检未通过，请按提示处理后重新预检。'), 'A06 红灯: 权威红灯 200 展示未通过提示: ' + redText);
            assert(redText.includes('现场排产资料已变更，请先刷新草稿。'), 'A06 红灯: 权威红灯 200（无 baseline）展示 blocker 明细: ' + redText);
            assert(!button(a07Mount2.tree, '重试核对上次结果'), 'A06 红灯: 匹配当前修订的权威红灯 200 发布后释放旧未决键');
            assert.strictEqual(button(a07Mount2.tree, '确认保存并采用').props.disabled, true, 'A06 红灯: 红灯状态下确认按钮禁用');

            // ③e R3-05 成功闭环（正向递增修订）：修订 4 重新预检通过 -> 503 未决 -> 服务端升到修订 5 -> 确认重新预检拉回修订 5 并签新票 -> 保留表单并采用为第 3 版
            a07PreviewMode = 'ok';
            click(button(a07Mount2.tree, '重新预检'));
            await a07Mount2.settle();
            assert.deepStrictEqual(a07PreviewBodies.at(-1), { expected_revision: 4 });
            nameInput2().props.onChange({ target: { value: '方案戊' } });
            await a07Mount2.settle();
            reasonInput2().props.onChange({ target: { value: '未决推进原因' } });
            await a07Mount2.settle();
            operatorInput2().props.onChange({ target: { value: '周工' } });
            await a07Mount2.settle();
            a07AdoptMode = '503_unlanded';
            click(button(a07Mount2.tree, '确认保存并采用'));
            await a07Mount2.settle();
            const frozenRev4Body = a07AdoptBodies.at(-1);
            assert(button(a07Mount2.tree, '重试核对上次结果'), 'R3-05: 修订 4 提交遇 503 进入未决态');
            const getsBeforeOkRe = a07GetCount, previewsBeforeOkRe = a07PreviewBodies.length, promptsBeforeOkRe = a07Prompts.length;
            a07GetMode = 'rev5';
            a07PreviewMode = 'ok';
            click(button(a07Mount2.tree, '重新预检'));
            await a07Mount2.settle();
            assert.strictEqual(a07Prompts.length, promptsBeforeOkRe + 1, 'R3-05: 确认成功路径弹且仅弹 1 次离开未决确认');
            WorkbenchGuards.resolvePrompt(a07Prompts.at(-1).id, true);
            await a07Mount2.settle();
            assert.strictEqual(a07Prompts.length, promptsBeforeOkRe + 1, 'R3-05: 确认成功路径零二次确认弹窗');
            assert.strictEqual(a07GetCount, getsBeforeOkRe + 1, 'R3-05: 确认后触发 1 次父草稿 GET 拉回修订 5');
            assert.strictEqual(a07PreviewBodies.length, previewsBeforeOkRe + 1, 'R3-05: 拉回修订 5 后触发 1 次预检');
            assert.deepStrictEqual(a07PreviewBodies.at(-1), { expected_revision: 5 }, 'R3-05: 预检携带最新 expected_revision: 5');
            assert(!button(a07Mount2.tree, '重试核对上次结果'), 'R3-05: 新预检发布后解除旧未决态');
            assert.strictEqual(nameInput2().props.value, '方案戊', 'R3-05: 签回新票后保留已填名称');
            assert.strictEqual(reasonInput2().props.value, '未决推进原因', 'R3-05: 签回新票后保留已填原因');
            assert.strictEqual(operatorInput2().props.value, '周工', 'R3-05: 签回新票后保留已填经办人');
            a07AdoptMode = 'ok';
            click(button(a07Mount2.tree, '确认保存并采用'));
            await a07Mount2.settle();
            assert.notStrictEqual(a07AdoptBodies.at(-1).write_token, frozenRev4Body.write_token, 'R3-05: 解除旧未决态后用新写票提交');
            assert(visible(a07Mount2.tree).includes('已保存方案《方案戊》并正式采用'), 'R3-05: 新票提交成功');
            assert(visible(a07Mount2.tree).includes('第 3 版'), 'Non-A #15: 新草稿 d3 采用生成第 3 版正式计划');
            click(button(a07Mount2.tree, '完成'));
            await a07Mount2.settle();
          } finally {
            a07Mount2.unmount();
          }

          // 第三段 ②c + A07：基于最新正式计划 v3 的新草稿 d4 遇 409 后父草稿变为 discarded：
          // 后端 save-and-adopt-preview 返回 HTTP 200 + can_adopt:false + draft_closed（无写票），
          // 保持弹窗与已填文本只读可见，名称/原因/经办人三字段全禁用，点取消零脏确认直接关窗！
          a07ActiveDraftRef = d4;
          a07BaselineVersion = 3; // 与当前正式计划 officialVersion=3 一致
          a07GetMode = 'rev1';
          a07PreviewMode = 'ok';
          a07AdoptMode = '409';
          const a07Mount3 = mountAdoptDraft(d4);
          const { name: nameInput3, reason: reasonInput3, operator: operatorInput3 } = inputsOf(a07Mount3);
          try {
            await a07Mount3.settle();
            click(button(a07Mount3.tree, '保存并正式采用'));
            await a07Mount3.settle();
            assert(visible(a07Mount3.tree).includes('当前试调草稿保留供另存对比，不能再次直接采用'), 'R5-A8: 可编辑草稿开一步采用窗展示诚实说明');
            nameInput3().props.onChange({ target: { value: '放弃草稿保留名' } });
            await a07Mount3.settle();
            reasonInput3().props.onChange({ target: { value: '放弃草稿保留原因' } });
            await a07Mount3.settle();
            operatorInput3().props.onChange({ target: { value: '赵工' } });
            await a07Mount3.settle();
            click(button(a07Mount3.tree, '确认保存并采用'));
            await a07Mount3.settle();
            a07GetMode = 'discarded';
            a07PreviewMode = 'draft_closed';
            click(button(a07Mount3.tree, '重新预检'));
            await a07Mount3.settle();
            assert.deepStrictEqual(a07PreviewBodies.at(-1), { expected_revision: 5 }, 'Non-A #14②: 拉回已放弃草稿修订 5 后同修订预检');
            assert(button(a07Mount3.tree, '取消'), 'R2-A07②c: 父草稿变 discarded 后保持弹窗打开');
            assert.strictEqual(nameInput3().props.value, '放弃草稿保留名', 'R2-A07②c: 父草稿变 discarded 后保留已填名称只读可见');
            assert.strictEqual(reasonInput3().props.value, '放弃草稿保留原因', 'R2-A07②c: 父草稿变 discarded 后保留已填原因只读可见');
            assert.strictEqual(operatorInput3().props.value, '赵工', 'R2-A07②c: 父草稿变 discarded 后保留已填经办人只读可见');
            assert.strictEqual(nameInput3().props.disabled, true, 'A07: 一步采用窗读回 discarded 后名称字段必须禁用');
            assert.strictEqual(reasonInput3().props.disabled, true, 'A07: 一步采用窗读回 discarded 后原因字段必须禁用');
            assert.strictEqual(operatorInput3().props.disabled, true, 'A07: 一步采用窗读回 discarded 后经办人字段必须禁用');
            assert(visible(a07Mount3.tree).includes('该草稿已明确放弃，只能读取原记录。'), 'R2-A07②c: HTTP 200 can_adopt=false 展示 draft_closed 拒绝说明: ' + visible(a07Mount3.tree));
            assert(!visible(a07Mount3.tree).includes('当前试调草稿保留供另存对比，不能再次直接采用'), 'R5-A8: discarded 草稿一步采用窗必须撤掉提交前说明');
            assert(!visible(a07Mount3.tree).includes('将在一次确认中保存为独立试调方案并发布为新一版正式计划'), 'R5-A8: discarded 草稿一步采用窗不显示保存并采用承诺');
            assert.strictEqual(button(a07Mount3.tree, '确认保存并采用').props.disabled, true, 'R2-A07②c: 已放弃草稿禁用确认按钮');
            const promptsBeforeClose = a07Prompts.length;
            click(button(a07Mount3.tree, '取消'));
            await a07Mount3.settle();
            assert.strictEqual(a07Prompts.length, promptsBeforeClose, 'A07: 一步采用窗读回 discarded 且无未决命令时点取消零脏确认弹窗');
            assert(!button(a07Mount3.tree, '确认保存并采用'), 'A07: 允许直接关闭弹窗');
          } finally {
            a07Mount3.unmount();
          }
        } finally {
          w.crypto = prevA07Crypto;
          unsubA07();
        }
      }

      // 17) R2-A09 + Non-A #14③：每方案唯一采用索引（0 -> 1 条）真实可达链路：
      //     采用前首屏 0 条 + 合法筛选 historical + 旧 snapshot_ref，首次正式采用 restart 遇 history.replaceState 抛 SecurityError，
      //     验证采用弹窗只显示成功回执（零报错）、宿主详情刷新照常触发、采用历史回到首屏无旧票重读（total_adoptions=1）并展示 restartWarning，
      //     随后切回「全部采用」展示该 1 条正式采用记录。
      {
        h.setStub('TrialGantt.jsx', Object.assign(() => null, { resourceNames: () => r => r, drawableResourceLanes: () => ({ batch: new Set(), machine: new Set(), operator: new Set() }) }));
        const a09ScenarioRef = h.reference(161);
        const a09Expiry = () => new Date(Date.now() + 15 * 60 * 1000).toISOString();
        const oldHistSnap = '9'.repeat(32), newHistSnap = '8'.repeat(32);
        const a09Scenario = mkSavedScenario({
          scenario_ref: a09ScenarioRef, name: '稳定采用方案',
        });
        const adoptedRecord = {
          receipt_ref: '1'.repeat(32), request_key: 'r'.repeat(32),
          committed_at_utc: '2026-10-10T01:00:00Z', current_state: 'current',
          committed_plan: { plan_ref: p2, version: 2, row_count: 2 },
          adoption: { application_operator: '王工', declared_operator: '王工', reason: '正式采用', adopted_at: '2026-10-10T09:00:00' },
        };
        let scenGetCount = 0, a09Adopted = false;
        const histQueries = [];
        h.serve({
          'GET /api/workbench/v1/trial/scenarios/*/adoption-history': call => {
            histQueries.push({ ...call.query });
            const statusFilter = call.query.status || 'all';
            const items = a09Adopted && (statusFilter === 'all' || statusFilter === 'current') ? [adoptedRecord] : [];
            return h.route.envelope({
              source: {
                scenario_ref: a09ScenarioRef, draft_ref: d1, base: { plan_ref: p1 },
                base_identity: { kind: 'official', plan_ref: p1, version: 1, display_name: '正式采用方案' },
                baseline: { plan_ref: p1, version: 1 }, saved_by: '王工', saved_at: '2026-10-10T09:00:00', save_request_key: 'k'.repeat(32),
              },
              total_adoptions: a09Adopted ? 1 : 0,
              items,
              page: { number: 1, size: Number(call.query.size || 20), total: items.length, pages: 1 },
            }, { snapshot_ref: a09Adopted ? newHistSnap : oldHistSnap, as_of: '2026-10-10T09:00:00' });
          },
          'GET /api/workbench/v1/trial/scenarios/*': () => {
            scenGetCount += 1;
            return h.route.envelope(a09Scenario, { snapshot_ref: 'S'.repeat(32), as_of: '2026-10-10T09:00:00' });
          },
          'POST /api/workbench/v1/trial/scenarios/*/adopt-preview': () => h.route.envelope({
            scenario_ref: a09ScenarioRef, draft_ref: d1, baseline: { plan_ref: p1, version: 1 },
            task_count: 2, scenario_task_count: 2,
            validation: { status: 'valid', can_adopt: true, issues: [] },
            write_context: { write_token: 'Q'.repeat(32), expires_at: a09Expiry(), capabilities: { 'trial.scenario.adopt': true }, blocked_reasons: [] },
          }, { as_of: '2026-10-10T09:00:00' }),
          'POST /api/workbench/v1/trial/scenarios/*/adopt': () => {
            a09Adopted = true;
            return {
              ok: true, schema_version: 1, result: 'committed', receipt_ref: 'd'.repeat(32), replayed: false, warnings: [],
              data: { scenario_ref: a09ScenarioRef, official_plan: { plan_ref: p2, version: 2 }, row_count: 2 },
            };
          },
        });
        const prevReplaceState = w.history.replaceState, prevHistState = w.history.state;
        let failRestartOnce = false;
        w.history.state = null;
        w.history.replaceState = next => {
          if (failRestartOnce) {
            failRestartOnce = false;
            const err = new Error('The operation is insecure.');
            err.name = 'SecurityError';
            throw err;
          }
          w.history.state = next;
        };
        const a09Mount = h.mount(TrialWorkspaceSession, {
          initialTarget: { scenario_ref: a09ScenarioRef }, onNavigate() {}, onTargetChange() {},
          renderAdoption: props => w.React.createElement(TrialAdoptionAction, props),
        });
        try {
          await a09Mount.settle();
          // 切换到「采用记录」（采用前首屏 0 条）并切换为合法筛选 historical，使 history.state 存下 status='historical' 与 oldHistSnap
          click(h.walk(a09Mount.tree).find(n => n.type === 'button' && n.props.role === 'tab' && visible(n) === '采用记录'));
          await a09Mount.settle();
          assert(visible(a09Mount.tree).includes('这个试调方案还没有正式采用记录。'), 'Non-A #14③: 采用前首屏 0 条');
          h.walk(a09Mount.tree).find(n => n.type === 'select' && n.props['aria-label'] === '采用状态')
            .props.onChange({ target: { value: 'historical' } });
          await a09Mount.settle();
          assert.strictEqual(histQueries.at(-1).status, 'historical', 'Non-A #14③: 前置已切到合法筛选 historical');
          assert.strictEqual(w.history.state.trialAdoptionHistory.status, 'historical');
          assert.strictEqual(w.history.state.trialAdoptionHistory.snapshot_ref, oldHistSnap, 'Non-A #14③: 前置 history.state 保存了旧 snapshot_ref');
          // 打开采用方案弹窗并填经办人
          click(button(a09Mount.tree, '采用方案'));
          await a09Mount.settle();
          const adoptModalNode = () => h.walk(a09Mount.tree).find(n => n.props && n.props.className && n.props.className.includes('ta-body'));
          h.walk(adoptModalNode()).find(n => n.type === 'input').props.onChange({ target: { value: '王工' } });
          await a09Mount.settle();
          // 注入 history.replaceState 在 restart 时抛 SecurityError，再点击「确认正式采用」
          const scenGetsBeforeAdopt = scenGetCount, histQueriesBeforeAdopt = histQueries.length;
          failRestartOnce = true;
          click(button(a09Mount.tree, '确认正式采用'));
          await a09Mount.settle();
          const modalText = visible(adoptModalNode());
          assert(modalText.includes('已确认：这次生成正式计划第 2 版，共 2 道工序。'), 'R2-A09: 采用弹窗必须显示服务端成功回执: ' + modalText);
          assert(!modalText.includes('操作未完成') && !modalText.includes('SecurityError') && !modalText.includes('insecure'),
            'R2-A09: 采用弹窗不得因 history.replaceState 异常显示失败报错: ' + modalText);
          assert.strictEqual(scenGetCount, scenGetsBeforeAdopt + 1, 'R2-A09: 宿主方案详情刷新必须照常触发');
          assert.strictEqual(histQueries.length, histQueriesBeforeAdopt + 1, 'R2-A09: 采用历史必须触发重读');
          assert.strictEqual(histQueries.at(-1).page, '1', 'R2-A09: 采用历史必须回到首屏第 1 页');
          assert.strictEqual(histQueries.at(-1).status, 'historical', 'R2-A09: restart 保留合法筛选 historical');
          assert.strictEqual(histQueries.at(-1).snapshot_ref, undefined, 'R2-A09: 重读采用历史绝不得携带旧 snapshot_ref');
          const histPanel = () => h.walk(a09Mount.tree).find(n => n.type === 'section' && n.props.className === 'trial-adoption-history');
          const histPanelText = visible(histPanel());
          assert(histPanelText.includes('共 1 次采用'), 'Non-A #14③: 首次正式采用后重读拿到 total_adoptions=1: ' + histPanelText);
          assert(histPanelText.includes('正式采用已生效，但本页查看状态保存失败；返回后筛选可能无法恢复。'),
            'R2-A09: 采用历史面板内必须精确展示 restartWarning: ' + histPanelText);
          // 切回「全部采用」确认可见该 1 条正式采用记录
          h.walk(histPanel()).find(n => n.type === 'select' && n.props['aria-label'] === '采用状态')
            .props.onChange({ target: { value: 'all' } });
          await a09Mount.settle();
          assert(visible(histPanel()).includes('正式计划第 2 版'), 'Non-A #14③: 切回全部采用展示刚生成的 1 条正式采用记录');
        } finally {
          w.history.replaceState = prevReplaceState;
          w.history.state = prevHistState;
          a09Mount.unmount();
        }
      }

      // 18) R3-08：工序编辑窗与保存/放弃弹窗刷新变为只读 discarded 后锁死、零假告警且无未决不弹脏守卫（503 未决仍保留重放与离开确认）。
      {
        h.setStub('TrialDetails.jsx', undefined);
        let r308Select = null, r308Toggle = null;
        h.setStub('TrialGantt.jsx', Object.assign(props => {
          r308Select = props.onInspect;
          r308Toggle = props.onToggleDetails;
          return null;
        }, { resourceNames: () => r => r, drawableResourceLanes: () => ({ batch: new Set(), machine: new Set(), operator: new Set() }) }));
        const r308Expiry = () => new Date(Date.now() + 15 * 60 * 1000).toISOString();
        const discardedWriteCtx = {
          write_token: null, expires_at: null,
          capabilities: { 'trial.save': false, 'trial.discard': false, 'trial.change': false },
          blocked_reasons: [{ code: 'draft_closed', message: '该草稿已明确放弃，只能读取原记录。' }],
        };
        const makeR308Draft = discarded => ({
          ...wsDraft,
          revision: discarded ? 2 : 1,
          status: discarded ? 'discarded' : 'editing',
          validation: { constraints_status: 'blocked', issues: [...warnTask.issues, ...blockTask.issues] },
          tasks: [warnTask, blockTask].map(t => discarded
            ? { ...t, edit_context: { can_change: false, blocked_reasons: [{ code: 'draft_closed', message: '该草稿已明确放弃，只能读取原记录。' }] } }
            : t),
          resources: discarded ? readonlyResources : resources,
          write_context: discarded
            ? discardedWriteCtx
            : { write_token: 'W'.repeat(32), expires_at: r308Expiry(), capabilities: { 'trial.save': true, 'trial.discard': true, 'trial.change': true }, blocked_reasons: [] },
        });
        let r308Discarded = false, r308SaveMode = 'ok';
        const r308ChangeCalls = [], r308SaveCalls = [];
        h.serve({
          'GET /api/workbench/v1/trial/drafts/*': () => h.route.envelope(makeR308Draft(r308Discarded), { snapshot_ref: 'S'.repeat(32), as_of: '2026-10-10T09:00:00' }),
          'POST /api/workbench/v1/trial/drafts/*/change': call => {
            r308ChangeCalls.push(call.body);
            return { ok: true, schema_version: 1, result: 'committed', receipt_ref: 'a'.repeat(32), replayed: false, warnings: [], data: makeR308Draft(false) };
          },
          'POST /api/workbench/v1/trial/drafts/*/save': call => {
            r308SaveCalls.push(JSON.parse(JSON.stringify(call.body)));
            if (r308SaveMode === '503') {
              return h.route.json(h.route.failure('server_busy', '系统正忙，结果尚未确认。', { retryable: true }), 503);
            }
            return {
              ok: true, schema_version: 1, result: 'committed', receipt_ref: 'b'.repeat(32), replayed: false, warnings: [],
              data: mkSavedScenario({ name: call.body.input.name }),
            };
          },
        });
        const r308Prompts = [];
        const unsubR308 = WorkbenchGuards.subscribe(p => { if (p) r308Prompts.push(p); });
        try {
          // ① TrialDetails 工序编辑窗刷新变为 discarded（R3-08 + A07）：
          //    服务端原安排为 M2/O2/08:00/false，用户在编辑窗改为 M1/O1/09:45/true 后刷新变为 discarded ->
          //    4 控件全 disabled 且值全部对称复位为服务端 M2/O2/08:00/false、0 假告警、拦截 submit（0 请求）、关闭不弹脏守卫
          r308Discarded = false;
          const editMount = h.mount(TrialWorkspaceSession, {
            initialTarget: { draft_ref: d1 }, onNavigate() {}, onTargetChange() {}, renderAdoption: () => null,
          });
          try {
            await editMount.settle();
            await r308Toggle();
            await editMount.settle();
            await r308Select(tWarn);
            await editMount.settle();
            click(button(editMount.tree, '调整此工序'));
            await editMount.settle();
            // 制造全部 4 项脏修改（服务端原值：M2 / O2 / 2026-10-10T08:00:00 / false）
            h.walk(editMount.tree).find(n => n.type === 'select' && n.props['aria-label'] === '调整设备')
              .props.onChange({ target: { value: m1 } });
            await editMount.settle();
            h.walk(editMount.tree).find(n => n.type === 'select' && n.props['aria-label'] === '调整人员')
              .props.onChange({ target: { value: o1 } });
            h.walk(editMount.tree).find(n => n.type === 'input' && n.props['aria-label'] === '调整开工')
              .props.onChange({ target: { value: '2026-10-10T09:45:00' } });
            checkLabel(editMount.tree, '顺延后道工序').props.onChange({ target: { checked: true } });
            await editMount.settle();
            // 另一页放弃草稿，本页点「刷新工序」返回 discarded（服务端安排仍为 M2/O2/08:00，与 baseSnapshot 相同）且省略资格映射
            r308Discarded = true;
            click(button(editMount.tree, '刷新工序'));
            await editMount.settle();
            const machineSel = h.walk(editMount.tree).find(n => n.type === 'select' && n.props['aria-label'] === '调整设备');
            const operatorSel = h.walk(editMount.tree).find(n => n.type === 'select' && n.props['aria-label'] === '调整人员');
            const startInput = h.walk(editMount.tree).find(n => n.type === 'input' && n.props['aria-label'] === '调整开工');
            const cascadeBox = checkLabel(editMount.tree, '顺延后道工序');
            assert.strictEqual(machineSel.props.disabled, true, 'R3-08: discarded 后设备控件必须 disabled');
            assert.strictEqual(operatorSel.props.disabled, true, 'R3-08: discarded 后人员控件必须 disabled');
            assert.strictEqual(startInput.props.disabled, true, 'R3-08: discarded 后开工控件必须 disabled');
            assert.strictEqual(cascadeBox.props.disabled, true, 'R3-08: discarded 后顺延控件必须 disabled');
            assert.strictEqual(machineSel.props.value, m2, 'A07: 转只读后设备显示值必须复位为服务端 M2');
            assert.strictEqual(operatorSel.props.value, o2, 'A07: 转只读后人员显示值必须复位为服务端 O2');
            assert.strictEqual(startInput.props.value, '2026-10-10T08:00:00', 'A07: 转只读后开工时间必须复位为服务端 08:00');
            assert.strictEqual(cascadeBox.props.checked, false, 'A07: 转只读后顺延勾选必须复位为 false');
            assert.strictEqual(button(editMount.tree, '保存调整').props.disabled, true, 'R3-08: discarded 后保存调整按钮必须 disabled');
            const allText = visible(editMount.tree);
            assert(!allText.includes('没有符合工种与授权的设备'), 'R3-08: discarded 省略资格映射后不得显示设备假告警: ' + allText);
            assert(!allText.includes('没有符合工种与授权的人员'), 'R3-08: discarded 省略资格映射后不得显示人员假告警: ' + allText);
            assert(!allText.includes('不符合工种资格'), 'R3-08: discarded 省略资格映射后不得显示资格假告警: ' + allText);
            // 表单 submit 事件被拦截，发 0 次命令请求
            h.walk(editMount.tree).find(n => n.type === 'form').props.onSubmit({ preventDefault() {} });
            await editMount.settle();
            assert.strictEqual(r308ChangeCalls.length, 0, 'R3-08: discarded 编辑窗 submit 必须拦截，发 0 次命令请求');
            // 无未决命令时关闭编辑窗不触发脏守卫
            const promptsBeforeCloseEdit = r308Prompts.length;
            click(button(editMount.tree, '取消编辑'));
            await editMount.settle();
            assert.strictEqual(r308Prompts.length, promptsBeforeCloseEdit, 'R3-08: discarded 编辑窗无未决命令时关闭不得触发脏守卫');
            assert(!h.walk(editMount.tree).find(n => n.type === 'form'), 'R3-08: 编辑窗已直接关闭');
          } finally {
            editMount.unmount();
          }

          // ② TrialWorkspace 保存弹窗与放弃弹窗刷新变为 discarded：名称输入框与确认勾选框全 disabled，无未决直接关闭不弹脏守卫；
          //    两窗都撤下保存或放弃的操作承诺，后端给的关闭原因只由确认按钮说一次，并经 aria-describedby 关联确认按钮（R10-A3）。
          const closedReason = '该草稿已明确放弃，只能读取原记录。';
          const dialogOf = tree => h.walk(tree).find(n => n.props && n.props.role === 'dialog');
          r308Discarded = false;
          const saveFinMount = h.mount(TrialWorkspaceSession, {
            initialTarget: { draft_ref: d1 }, onNavigate() {}, onTargetChange() {}, renderAdoption: () => null,
          });
          try {
            await saveFinMount.settle();
            click(button(saveFinMount.tree, '保存试调方案'));
            await saveFinMount.settle();
            assert(visible(saveFinMount.tree).includes('当前草稿保持可继续试调'), 'R5-A8: 可编辑草稿保存弹窗保留可继续试调说明');
            h.walk(saveFinMount.tree).find(n => n.type === 'input' && n.props['aria-label'] === '试调方案名称')
              .props.onChange({ target: { value: '即将只读方案' } });
            await saveFinMount.settle();
            r308Discarded = true;
            click(button(saveFinMount.tree, '刷新草稿'));
            await saveFinMount.settle();
            assert(!visible(saveFinMount.tree).includes('当前草稿保持可继续试调'), 'R5-A8: discarded 草稿保存弹窗必须撤掉可继续试调承诺');
            once(dialogOf(saveFinMount.tree), closedReason, 1);
            assert.strictEqual(h.walk(saveFinMount.tree).find(n => n.type === 'input' && n.props['aria-label'] === '试调方案名称').props.disabled, true,
              'R3-08: 保存弹窗变为 discarded 后名称输入框必须 disabled');
            assert.strictEqual(button(saveFinMount.tree, '确认保存试调方案').props.disabled, true,
              'R3-08: 保存弹窗变为 discarded 后确认按钮必须 disabled');
            const promptsBeforeCloseSave = r308Prompts.length;
            click(button(saveFinMount.tree, '取消'));
            await saveFinMount.settle();
            assert.strictEqual(r308Prompts.length, promptsBeforeCloseSave, 'R3-08: 保存弹窗变为 discarded 且无未决时可直接关闭不弹脏守卫');
            assert(!button(saveFinMount.tree, '确认保存试调方案'), 'R3-08: 保存弹窗已直接关闭');
          } finally {
            saveFinMount.unmount();
          }

          r308Discarded = false;
          const discardFinMount = h.mount(TrialWorkspaceSession, {
            initialTarget: { draft_ref: d1 }, onNavigate() {}, onTargetChange() {}, renderAdoption: () => null,
          });
          try {
            await discardFinMount.settle();
            click(button(discardFinMount.tree, '放弃草稿'));
            await discardFinMount.settle();
            assert(visible(dialogOf(discardFinMount.tree)).includes('放弃后草稿不可继续调整'), 'R10-A3: 可编辑草稿放弃弹窗保留放弃后果说明');
            checkLabel(discardFinMount.tree, '确认放弃当前草稿').props.onChange({ target: { checked: true } });
            await discardFinMount.settle();
            r308Discarded = true;
            click(button(discardFinMount.tree, '刷新草稿'));
            await discardFinMount.settle();
            assert(!visible(dialogOf(discardFinMount.tree)).includes('放弃后草稿不可继续调整'), 'R10-A3: discarded 草稿放弃弹窗撤下放弃后果承诺');
            once(dialogOf(discardFinMount.tree), closedReason, 1);
            assert.strictEqual(checkLabel(discardFinMount.tree, '确认放弃当前草稿').props.disabled, true,
              'R3-08: 放弃弹窗变为 discarded 后确认勾选框必须 disabled');
            assert.strictEqual(button(discardFinMount.tree, '确认放弃').props.disabled, true,
              'R3-08: 放弃弹窗变为 discarded 后确认按钮必须 disabled');
            const promptsBeforeCloseDiscard = r308Prompts.length;
            click(button(discardFinMount.tree, '取消'));
            await discardFinMount.settle();
            assert.strictEqual(r308Prompts.length, promptsBeforeCloseDiscard, 'R3-08: 放弃弹窗变为 discarded 且无未决时可直接关闭不弹脏守卫');
            assert(!button(discardFinMount.tree, '确认放弃'), 'R3-08: 放弃弹窗已直接关闭');
          } finally {
            discardFinMount.unmount();
          }

          // ③ 503 未决命令对照：保存弹窗存在 503 未决命令时仍保留重放与离开确认
          r308Discarded = false;
          r308SaveMode = '503';
          const unconfMount = h.mount(TrialWorkspaceSession, {
            initialTarget: { draft_ref: d1 }, onNavigate() {}, onTargetChange() {}, renderAdoption: () => null,
          });
          try {
            await unconfMount.settle();
            click(button(unconfMount.tree, '保存试调方案'));
            await unconfMount.settle();
            h.walk(unconfMount.tree).find(n => n.type === 'input' && n.props['aria-label'] === '试调方案名称')
              .props.onChange({ target: { value: '未决保存方案' } });
            await unconfMount.settle();
            click(button(unconfMount.tree, '确认保存试调方案'));
            await unconfMount.settle();
            const frozenSaveBody = r308SaveCalls.at(-1);
            assert(button(unconfMount.tree, '重试核对上次结果'), 'R3-08: 503 后保存弹窗进入未决态');
            const promptsBeforeLeave = r308Prompts.length;
            click(button(unconfMount.tree, '取消'));
            await unconfMount.settle();
            assert.strictEqual(r308Prompts.length, promptsBeforeLeave + 1, 'R3-08: 有 503 未决命令时关闭弹窗必须触发离开确认');
            WorkbenchGuards.resolvePrompt(r308Prompts.at(-1).id, false);
            await unconfMount.settle();
            assert(button(unconfMount.tree, '重试核对上次结果'), 'R3-08: 取消离开后保留未决重放入口');
            r308SaveMode = 'ok';
            click(button(unconfMount.tree, '重试核对上次结果'));
            await unconfMount.settle();
            assert.deepStrictEqual(r308SaveCalls.at(-1), frozenSaveBody, 'R3-08: 503 未决重放原样发送冻结请求');
            assert(visible(unconfMount.tree).includes('已保存为方案《未决保存方案》。'), 'R3-08: 未决重放提交成功');
          } finally {
            unconfMount.unmount();
          }
        } finally {
          unsubR308();
        }
      }

      // 18b) R9-A3 + R10-B5：另一页的写入推进了草稿修订并换发新写票，本页持旧票的保存、放弃与工序调整被 409 撤票：
      //      改字段、改方案名、关窗重开都会清掉这一次的报错，但不能提交的原因不随之消失——主按钮持续禁用，原因只出现一次并经
      //      aria-describedby 关联主按钮，直接触发也发 0 条写请求；刷新读回新修订与新写票后恢复提交资格。
      //      草稿在另一页被放弃后，本页放弃窗持旧票被拒，刷新读回 discarded 终态后改由后端的关闭原因说明（R10-A3）。
      {
        h.setStub('TrialDetails.jsx', undefined);
        let r9Select = null, r9Toggle = null;
        h.setStub('TrialGantt.jsx', Object.assign(props => {
          r9Select = props.onInspect;
          r9Toggle = props.onToggleDetails;
          return null;
        }, { resourceNames: () => r => r, drawableResourceLanes: () => ({ batch: new Set(), machine: new Set(), operator: new Set() }) }));
        const staleMessage = '试调草稿已变化，请刷新后再提交。';
        const finishRevoked = '当前试调草稿或正式计划已更新，请点击「刷新草稿」后再提交';
        const changeRevoked = '当前试调草稿或正式计划已更新，请点击「刷新工序」后再保存调整';
        const closedReason = '该草稿已明确放弃，只能读取原记录。';
        const dialogOf = tree => h.walk(tree).find(n => n.props && n.props.role === 'dialog');
        const [tokenT, tokenU, tokenV] = ['T', 'U', 'V'].map(ch => ch.repeat(32));
        const r9Validation = { constraints_status: 'blocked', issues: [...warnTask.issues, ...blockTask.issues] };
        const closed = [{ code: 'draft_closed', message: closedReason }];
        // 服务端的草稿头：另一页的写入推进修订并换发新写票；放弃后草稿只读，不再签发写票。
        let r9Head = { revision: 1, status: 'editing', write_token: tokenT };
        const advance = change => { r9Head = { ...r9Head, revision: r9Head.revision + 1, ...change }; };
        const r9Draft = () => r9Head.status === 'editing'
          ? { ...wsDraft, revision: r9Head.revision, validation: r9Validation, write_context: { ...wsDraft.write_context, write_token: r9Head.write_token } }
          : { ...wsDraft, revision: r9Head.revision, status: r9Head.status, validation: r9Validation, resources: readonlyResources,
            tasks: wsDraft.tasks.map(t => ({ ...t, edit_context: { can_change: false, blocked_reasons: closed } })),
            write_context: { write_token: null, expires_at: null, capabilities: { 'trial.save': false, 'trial.discard': false, 'trial.change': false }, blocked_reasons: closed } };
        let r9Reads = 0;
        const r9Writes = [];
        // 本页每次写入都在另一页推进修订之后发出，持的是推进前读到的旧票：服务端按旧票拒绝。
        const staleWrite = (action, call) => {
          r9Writes.push([action, call.body.write_token]);
          return h.route.json(h.route.failure('stale_write', staleMessage), 409);
        };
        h.serve({
          'GET /api/workbench/v1/trial/drafts/*': () => { r9Reads++; return h.route.envelope(r9Draft(), { snapshot_ref: 'S'.repeat(32), as_of: '2026-10-10T09:00:00' }); },
          'POST /api/workbench/v1/trial/drafts/*/save': call => staleWrite('save', call),
          'POST /api/workbench/v1/trial/drafts/*/discard': call => staleWrite('discard', call),
          'POST /api/workbench/v1/trial/drafts/*/change': call => staleWrite('change', call),
        });
        const unsubR9 = WorkbenchGuards.subscribe(p => { if (p) WorkbenchGuards.resolvePrompt(p.id, true); });
        const r9Mount = h.mount(TrialWorkspaceSession, {
          initialTarget: { draft_ref: d1 }, onNavigate() {}, onTargetChange() {}, renderAdoption: () => null,
        });
        const nameInput = () => h.walk(r9Mount.tree).find(n => n.type === 'input' && n.props['aria-label'] === '试调方案名称');
        const startInput = () => h.walk(r9Mount.tree).find(n => n.type === 'input' && n.props['aria-label'] === '调整开工');
        const noReason = () => !h.walk(r9Mount.tree).some(n => n.type === 'button' && n.props['data-wb-disabled-reason']);
        try {
          await r9Mount.settle();
          // ① 另一页改动了草稿（修订 2、新票 U）：本页持旧票 T 保存方案被 409 撤票，这次拒绝与不能提交的原因同时说明。
          advance({ write_token: tokenU });
          click(button(r9Mount.tree, '保存试调方案'));
          await r9Mount.settle();
          nameInput().props.onChange({ target: { value: '撤票方案' } });
          await r9Mount.settle();
          click(button(r9Mount.tree, '确认保存试调方案'));
          await r9Mount.settle();
          assert.deepStrictEqual(r9Writes, [['save', tokenT]], 'R9-A3 Finish: 保存发出读到的旧票 T 并被 409 拒绝');
          assert(visible(r9Mount.tree).includes(staleMessage), 'R9-A3 Finish: 409 后照常显示这次拒绝');
          once(r9Mount.tree, finishRevoked, 1);
          // ② 改方案名清掉这一次的报错，撤票原因仍在，确认按钮锁住，直接触发也不发请求。
          nameInput().props.onChange({ target: { value: '撤票方案二' } });
          await r9Mount.settle();
          assert(!visible(r9Mount.tree).includes(staleMessage), 'R9-A3 Finish: 改方案名清掉单次报错');
          once(r9Mount.tree, finishRevoked, 1);
          const r9Body = h.walk(r9Mount.tree).find(n => n.props && n.props.className === 'trial-modal-body');
          assert(!h.walk(r9Body).some(n => n.type === 'input' && n.props.type === 'checkbox'), 'R9-A3 Finish: 保存方案没有确认勾选');
          assert.strictEqual(button(r9Mount.tree, '确认保存试调方案').props.disabled, true, 'R9-A3 Finish: 撤票后确认按钮锁住');
          click(button(r9Mount.tree, '确认保存试调方案'));
          await r9Mount.settle();
          assert.strictEqual(r9Writes.length, 1, 'R9-A3 Finish: 撤票后直接触发保存发 0 条写请求');
          // ③ 关窗重开保存窗（关窗清掉报错）并重填名称：仍是同一条原因。
          click(button(r9Mount.tree, '取消'));
          await r9Mount.settle();
          assert(!button(r9Mount.tree, '确认保存试调方案'), 'R9-A3 Finish: 保存窗已关闭');
          click(button(r9Mount.tree, '保存试调方案'));
          await r9Mount.settle();
          once(r9Mount.tree, finishRevoked, 1);
          nameInput().props.onChange({ target: { value: '撤票方案三' } });
          await r9Mount.settle();
          once(r9Mount.tree, finishRevoked, 1);
          // ④ 持同一张旧票的放弃窗同样说明撤票原因。
          click(button(r9Mount.tree, '取消'));
          await r9Mount.settle();
          click(button(r9Mount.tree, '放弃草稿'));
          await r9Mount.settle();
          once(r9Mount.tree, finishRevoked, 1);
          assert.strictEqual(checkLabel(r9Mount.tree, '确认放弃当前草稿').props.disabled, true, 'R9-A3 Discard: 撤票后确认勾选锁住');
          // ⑤ 刷新草稿读回修订 2 与新票 U：撤票原因撤下，恢复放弃资格。
          click(button(r9Mount.tree, '刷新草稿'));
          await r9Mount.settle();
          assert.strictEqual(r9Reads, 2, 'R10-B5 Discard: 刷新草稿读回另一页推进后的草稿');
          assert(noReason() && !visible(r9Mount.tree).includes(finishRevoked), 'R10-B5 Discard: 读回新修订与新票之后撤票原因撤下');
          checkLabel(r9Mount.tree, '确认放弃当前草稿').props.onChange({ target: { checked: true } });
          await r9Mount.settle();
          assert.strictEqual(button(r9Mount.tree, '确认放弃').props.disabled, false, 'R10-B5 Discard: 读回新票之后恢复放弃资格');
          click(button(r9Mount.tree, '取消'));
          await r9Mount.settle();

          // ⑥ 另一页再次改动（修订 3、新票 V）：本页持票 U 的工序调整被 409 撤票，改字段清掉报错、取消编辑后重开编辑器，
          //    「保存调整」仍禁用并说明原因；刷新工序读回修订 3 与新票 V 后恢复。
          await r9Toggle();
          await r9Mount.settle();
          await r9Select(tWarn);
          await r9Mount.settle();
          click(button(r9Mount.tree, '调整此工序'));
          await r9Mount.settle();
          advance({ write_token: tokenV });
          startInput().props.onChange({ target: { value: '2026-10-10T09:00:00' } });
          await r9Mount.settle();
          h.walk(r9Mount.tree).find(n => n.type === 'form').props.onSubmit({ preventDefault() {} });
          await r9Mount.settle();
          assert.deepStrictEqual(r9Writes.at(-1), ['change', tokenU], 'R10-B5 TrialDetails: 调整发出读到的票 U 并被 409 拒绝');
          assert(visible(r9Mount.tree).includes(staleMessage), 'R9-A3 TrialDetails: 409 后编辑器照常显示这次拒绝');
          once(r9Mount.tree, changeRevoked, 1);
          startInput().props.onChange({ target: { value: '2026-10-10T09:30:00' } });
          await r9Mount.settle();
          assert(!visible(r9Mount.tree).includes(staleMessage), 'R9-A3 TrialDetails: 改字段清掉单次报错');
          once(r9Mount.tree, changeRevoked, 1);
          h.walk(r9Mount.tree).find(n => n.type === 'form').props.onSubmit({ preventDefault() {} });
          await r9Mount.settle();
          assert.strictEqual(r9Writes.length, 2, 'R9-A3 TrialDetails: 撤票后直接提交发 0 条写请求');
          click(button(r9Mount.tree, '取消编辑'));
          await r9Mount.settle();
          assert(!h.walk(r9Mount.tree).find(n => n.type === 'form'), 'R9-A3 TrialDetails: 编辑器已关闭');
          click(button(r9Mount.tree, '调整此工序'));
          await r9Mount.settle();
          once(r9Mount.tree, changeRevoked, 1);
          click(button(r9Mount.tree, '刷新工序'));
          await r9Mount.settle();
          assert.strictEqual(r9Reads, 3, 'R10-B5 TrialDetails: 刷新工序读回另一页推进后的草稿');
          assert(noReason() && !visible(r9Mount.tree).includes(changeRevoked), 'R9-A3 TrialDetails: 刷新工序读回新票后撤票原因撤下');
          assert.strictEqual(button(r9Mount.tree, '保存调整').props.disabled, false, 'R10-B5 TrialDetails: 读回新票之后恢复调整资格');
          click(button(r9Mount.tree, '取消编辑'));
          await r9Mount.settle();

          // ⑦ 另一页放弃了草稿（修订 4、不再签发写票）：本页放弃窗持票 V 被 409 撤票，关窗重开仍说明撤票原因、直接触发发 0 条写请求；
          //    刷新草稿读回 discarded 终态，撤票原因换成后端的关闭原因，只由确认按钮说一次，放弃后果的承诺撤下（R10-A3）。
          advance({ status: 'discarded', write_token: null });
          click(button(r9Mount.tree, '放弃草稿'));
          await r9Mount.settle();
          checkLabel(r9Mount.tree, '确认放弃当前草稿').props.onChange({ target: { checked: true } });
          await r9Mount.settle();
          click(button(r9Mount.tree, '确认放弃'));
          await r9Mount.settle();
          assert.deepStrictEqual(r9Writes.at(-1), ['discard', tokenV], 'R10-B5 Discard: 放弃发出读到的票 V 并被 409 拒绝');
          once(dialogOf(r9Mount.tree), finishRevoked, 1);
          click(button(r9Mount.tree, '取消'));
          await r9Mount.settle();
          click(button(r9Mount.tree, '放弃草稿'));
          await r9Mount.settle();
          assert(!visible(r9Mount.tree).includes(staleMessage), 'R9-A3 Discard: 关窗重开清掉单次报错');
          once(dialogOf(r9Mount.tree), finishRevoked, 1);
          click(button(r9Mount.tree, '确认放弃'));
          await r9Mount.settle();
          assert.strictEqual(r9Writes.length, 3, 'R9-A3 Discard: 撤票后直接触发放弃发 0 条写请求');
          click(button(r9Mount.tree, '刷新草稿'));
          await r9Mount.settle();
          assert.strictEqual(r9Reads, 4, 'R10-B5 Discard: 刷新草稿读回已放弃的草稿');
          const closedDialog = dialogOf(r9Mount.tree);
          assert(!visible(closedDialog).includes(finishRevoked), 'R10-A3 Discard: 读回 discarded 后撤票原因撤下');
          assert(!visible(closedDialog).includes('放弃后草稿不可继续调整'), 'R10-A3 Discard: 读回 discarded 后撤下放弃后果承诺');
          once(closedDialog, closedReason, 1);
          assert.strictEqual(checkLabel(r9Mount.tree, '确认放弃当前草稿').props.disabled, true, 'R10-A3 Discard: 读回 discarded 后确认勾选锁住');
          click(button(r9Mount.tree, '确认放弃'));
          await r9Mount.settle();
          assert.strictEqual(r9Writes.length, 3, 'R10-A3 Discard: 已放弃草稿直接触发放弃发 0 条写请求');
          click(button(r9Mount.tree, '取消'));
          await r9Mount.settle();
          assert(!button(r9Mount.tree, '确认放弃'), 'R10-A3 Discard: 已放弃草稿的放弃窗可直接关闭');
        } finally {
          r9Mount.unmount();
          unsubR9();
        }
      }

      // 18c) 打开目标的身份（类型与编号）真的换了才通知宿主写历史条目并解除侧栏锁：同一草稿上的工序调整成功、放弃成功，
      //      以及从列表再次打开当前已打开的草稿或方案都不通知；换到另一个方案才通知一次。
      {
        h.setStub('TrialDetails.jsx', undefined);
        let sameSelect = null, sameToggle = null;
        h.setStub('TrialGantt.jsx', Object.assign(props => {
          sameSelect = props.onInspect;
          sameToggle = props.onToggleDetails;
          return null;
        }, { resourceNames: () => r => r, drawableResourceLanes: () => ({ batch: new Set(), machine: new Set(), operator: new Set() }) }));
        const sameMeta = { snapshot_ref: 'S'.repeat(32), as_of: '2026-10-10T09:00:00' };
        const sameClosed = [{ code: 'draft_closed', message: '该草稿已明确放弃，只能读取原记录。' }];
        let sameDiscarded = false;
        const sameDraft = () => sameDiscarded
          ? { ...wsDraft, revision: 3, status: 'discarded', write_context: { write_token: null, expires_at: null, capabilities: { 'trial.save': false, 'trial.discard': false, 'trial.change': false }, blocked_reasons: sameClosed } }
          : wsDraft;
        const sameWrites = [];
        const committed = data => ({ ok: true, schema_version: 1, result: 'committed', receipt_ref: 'a'.repeat(32), replayed: false, warnings: [], data });
        h.serve({
          'GET /api/workbench/v1/trial/drafts/*': () => h.route.envelope(sameDraft(), sameMeta),
          'POST /api/workbench/v1/trial/drafts/*/change': () => { sameWrites.push('change'); return committed({ draft_ref: d1, status: 'editing', cascaded_successor_count: 0 }); },
          'POST /api/workbench/v1/trial/drafts/*/discard': () => { sameWrites.push('discard'); sameDiscarded = true; return committed(sameDraft()); },
          'GET /api/workbench/v1/trial/drafts': () => h.route.envelope({
            items: [{ draft_ref: d1, display_name: '正式计划 v1的试调', base_display_name: '正式计划 v1', status: 'editing',
              task_count: 2, scenario_count: 1, latest_saved_at: '2026-10-10T08:30:00', updated_at: '2026-10-10T08:00:00', local_operator: '王工',
              open_target: { kind: 'draft', draft_ref: d1 }, detail_target: '/api/workbench/v1/trial/drafts/' + d1 }],
            page: { number: 1, size: 20, total: 1, pages: 1 },
          }, sameMeta),
          'GET /api/workbench/v1/trial/scenarios': () => h.route.envelope({
            items: [{ scenario_ref: s1, display_name: '方案乙', base_display_name: '正式计划 v1', status: 'saved',
              task_count: 2, updated_at: '2026-10-10T08:30:00', local_operator: '王工',
              open_target: { kind: 'scenario', scenario_ref: s1 }, detail_target: '/api/workbench/v1/trial/scenarios/' + s1 }],
            page: { number: 1, size: 20, total: 1, pages: 1 },
          }, sameMeta),
          'GET /api/workbench/v1/trial/scenarios/*': () => h.route.envelope(mkSavedScenario(), sameMeta),
        });
        const sameUpdates = [];
        const sameMount = h.mount(TrialWorkspaceSession, {
          initialTarget: { draft_ref: d1 }, onNavigate() {}, onTargetChange: next => sameUpdates.push(JSON.parse(JSON.stringify(next))), renderAdoption: () => null,
        });
        const openFromList = async (tab, ref) => {
          click(button(sameMount.tree, '草稿 / 试调方案列表'));
          await sameMount.settle();
          if (tab) { click(button(sameMount.tree, tab)); await sameMount.settle(); }
          click(button(h.walk(sameMount.tree).find(n => n.type === 'tr' && n.props['data-trial-ref'] === ref), '打开'));
          await sameMount.settle();
        };
        const openKind = () => workspaceNode(sameMount.tree).props['data-open-kind'] + ':' + workspaceNode(sameMount.tree).props['data-open-ref'];
        try {
          await sameMount.settle();
          await sameToggle();
          await sameMount.settle();
          await sameSelect(tWarn);
          await sameMount.settle();
          click(button(sameMount.tree, '调整此工序'));
          await sameMount.settle();
          h.walk(sameMount.tree).find(n => n.type === 'input' && n.props['aria-label'] === '调整开工').props.onChange({ target: { value: '2026-10-10T09:00:00' } });
          await sameMount.settle();
          h.walk(sameMount.tree).find(n => n.type === 'form').props.onSubmit({ preventDefault() {} });
          await sameMount.settle();
          assert(sameWrites.includes('change') && visible(sameMount.tree).includes('试调已保存。'), '同一草稿上的工序调整成功: ' + visible(sameMount.tree));
          assert.deepStrictEqual(sameUpdates, [], '同一草稿上的工序调整成功不通知宿主换目标');
          await openFromList(null, d1);
          assert.strictEqual(openKind(), 'draft:' + d1);
          assert.deepStrictEqual(sameUpdates, [], '从列表再次打开当前草稿不通知宿主换目标');
          click(button(sameMount.tree, '放弃草稿'));
          await sameMount.settle();
          checkLabel(sameMount.tree, '确认放弃当前草稿').props.onChange({ target: { checked: true } });
          await sameMount.settle();
          click(button(sameMount.tree, '确认放弃'));
          await sameMount.settle();
          assert(sameWrites.includes('discard') && visible(sameMount.tree).includes('草稿已放弃。'), '同一草稿放弃成功: ' + visible(sameMount.tree));
          assert.deepStrictEqual(sameUpdates, [], '同一草稿放弃成功不通知宿主换目标');
          await openFromList('试调方案', s1);
          assert.strictEqual(openKind(), 'scenario:' + s1);
          assert.deepStrictEqual(sameUpdates, [{ scenario_ref: s1 }], '换到另一个方案才通知宿主一次');
          await openFromList('试调方案', s1);
          assert.deepStrictEqual(sameUpdates, [{ scenario_ref: s1 }], '从列表再次打开当前方案不通知宿主换目标');
        } finally {
          sameMount.unmount();
        }
      }

      // 19) R3-09 + A08：采用记录页签与内存回退原子清除及挂载子页重置（含连续 replaceState 失败时保留内存最新筛选 adoptions/historical 不倒退）。
      {
        h.setStub('TrialGantt.jsx', Object.assign(() => null, { resourceNames: () => r => r, drawableResourceLanes: () => ({ batch: new Set(), machine: new Set(), operator: new Set() }) }));
        const TrialAdoptionHistoryState = h.module('TrialAdoptionHistoryState.js').TrialAdoptionHistoryState;
        const r309ScenarioRef = h.reference(169);
        const r309Scenario = mkSavedScenario({
          scenario_ref: r309ScenarioRef, name: '页签清除测试方案',
        });
        const r309Queries = [];
        let snapSeq = 0;
        h.serve({
          'GET /api/workbench/v1/trial/scenarios/*/adoption-history': call => {
            r309Queries.push({ ...call.query });
            snapSeq += 1;
            const snap = ('A' + String(snapSeq)).padEnd(32, '0');
            return h.route.envelope({
              source: {
                scenario_ref: r309ScenarioRef, draft_ref: d1, base: { plan_ref: p1 },
                base_identity: { kind: 'official', plan_ref: p1, version: 1, display_name: '正式采用方案' },
                baseline: { plan_ref: p1, version: 1 }, saved_by: '王工', saved_at: '2026-10-10T09:00:00', save_request_key: 'k'.repeat(32),
              },
              total_adoptions: 0, items: [],
              page: { number: 1, size: Number(call.query.size || 20), total: 0, pages: 1 },
            }, { snapshot_ref: snap, as_of: '2026-10-10T09:00:00' });
          },
        });
        const prevReplaceState = w.history.replaceState;
        const prevState = w.history.state;
        const prevSetItem = w.localStorage.setItem;
        const wbEntry = { view: 'trial', context: { scenario_ref: r309ScenarioRef } };
        const replaceLog = [];
        const statefulReplace = next => {
          w.history.state = next;
          replaceLog.push(next ? JSON.parse(JSON.stringify(next)) : next);
        };
        w.history.replaceState = statefulReplace;
        w.history.replaceState({ workbench: wbEntry }, '', w.location.href);
        const r309Mount = h.mount(TrialResults.Results, {
          data: r309Scenario, adoptions: 0, onSelect() {},
        });
        const findTab = label => h.walk(r309Mount.tree).find(n => n.type === 'button' && n.props.role === 'tab' && visible(n).startsWith(label));
        const statusSelect = () => h.walk(r309Mount.tree).find(n => n.type === 'select' && n.props['aria-label'] === '采用状态');
        try {
          await r309Mount.settle();
          // 先正常进「采用记录」写入 history.state.trialAdoptionHistory，再切到「批次对比」
          click(findTab('采用记录'));
          await r309Mount.settle();
          assert(w.history.state && w.history.state.trialAdoptionHistory, 'R3-09: 前置已写入 history.state.trialAdoptionHistory');
          click(findTab('批次对比'));
          await r309Mount.settle();

          // 场景 A（停留在 adoptions 页签保持挂载）：
          // 注入 history.replaceState 暂时失败 -> 点「采用记录」唤出「清除本页页签记录」-> 选「历史版」落入内存回退含 snapshot_ref ->
          // 恢复 replaceState -> 不切出页签直接点「清除本页页签记录」-> H.clear 清除 history.state 与内存回退，挂载子页重挂并以 status='all'、page='1'、无 snapshot_ref 重读
          w.history.replaceState = () => {
            const err = new Error('The operation is insecure.');
            err.name = 'SecurityError';
            throw err;
          };
          click(findTab('采用记录'));
          await r309Mount.settle();
          statusSelect().props.onChange({ target: { value: 'historical' } });
          await r309Mount.settle();
          const staleHistSnap = ('A' + String(snapSeq)).padEnd(32, '0');
          assert.strictEqual(r309Queries.at(-1).status, 'historical', 'R3-09 A: 已在内存回退中选为 historical');
          assert(button(r309Mount.tree, '清除本页页签记录'), 'R3-09 A: replaceState 失败后显示「清除本页页签记录」');
          // A08：replaceState 持续抛 SecurityError 时点「清除本页页签记录」不得先删内存回退，再点「刷新本页页签记录」仍保留 adoptions / historical！
          const queriesBeforeFailedClear = r309Queries.length;
          click(button(r309Mount.tree, '清除本页页签记录'));
          await r309Mount.settle();
          assert(visible(r309Mount.tree).includes('本页试调页签记录清除失败，请重试。'), 'A08: replaceState 抛错时展示清除失败提示');
          assert.strictEqual(r309Queries.length, queriesBeforeFailedClear, 'A08: 清除失败时不递增 clearSeq、不重挂子页');
          assert.strictEqual(statusSelect().props.value, 'historical', 'A08: 清除失败时当前子页仍保留 historical');
          const restoredAfterFail = TrialAdoptionHistoryState.restore(r309ScenarioRef);
          assert.strictEqual(restoredAfterFail.tab, 'adoptions', 'A08: 清除失败后内存仍保留最新页签 adoptions');
          assert.strictEqual(restoredAfterFail.status, 'historical', 'A08: 清除失败后内存仍保留最新筛选 historical');
          click(button(r309Mount.tree, '刷新本页页签记录'));
          await r309Mount.settle();
          assert(statusSelect(), 'A08: 清除失败后点刷新本页页签记录仍停留在采用记录页签，不退回旧 history.state 的 delivery');
          assert.strictEqual(statusSelect().props.value, 'historical', 'A08: 清除失败后点刷新本页页签记录仍保留 historical 筛选');
          assert.strictEqual(TrialAdoptionHistoryState.restore(r309ScenarioRef).status, 'historical', 'A08: 刷新页签记录后内存筛选仍为 historical');
          // 再次切到「批次对比」再回「采用记录」触发 replaceState 失败唤出清除按钮，随后恢复 replaceState 完成原子清除
          click(findTab('批次对比'));
          await r309Mount.settle();
          click(findTab('采用记录'));
          await r309Mount.settle();
          assert.strictEqual(statusSelect().props.value, 'historical', 'A08: 切出再切回仍恢复内存最新筛选 historical');
          assert(button(r309Mount.tree, '清除本页页签记录'), 'R3-09 A: 恢复前仍可见清除按钮');
          w.history.replaceState = statefulReplace;
          const queriesBeforeStayClear = r309Queries.length, logBeforeStayClear = replaceLog.length;
          click(button(r309Mount.tree, '清除本页页签记录'));
          await r309Mount.settle();
          const clearedEntry = replaceLog[logBeforeStayClear];
          assert(clearedEntry, 'R3-09 A: 点击清除必须调用 history.replaceState 清除历史状态');
          assert.strictEqual(clearedEntry.trialAdoptionHistory, undefined, 'R3-09 A: 清除动作本身必须先移除 history.state.trialAdoptionHistory');
          assert.deepStrictEqual(clearedEntry.workbench, wbEntry, 'R3-09 A: 清除时必须完整保留 history.state.workbench');
          assert.strictEqual(r309Queries.length, queriesBeforeStayClear + 1, 'R3-09 A: 停留在 adoptions 页签清除必须重挂子页并立即重读');
          assert.strictEqual(r309Queries.at(-1).status, 'all', 'R3-09 A: 停留重挂后请求必须回到默认 status=all');
          assert.strictEqual(r309Queries.at(-1).page, '1', 'R3-09 A: 停留重挂后请求必须回到 page=1');
          assert.strictEqual(r309Queries.at(-1).snapshot_ref, undefined, 'R3-09 A: 停留重挂后请求绝不携带旧 snapshot_ref');
          assert.strictEqual(w.history.state.trialAdoptionHistory.status, 'all', 'R3-09 A: 重挂重读后写入的新状态为默认 status=all');
          assert.notStrictEqual(w.history.state.trialAdoptionHistory.snapshot_ref, staleHistSnap, 'R3-09 A: 重挂重读后不再残留旧 snapshot_ref');
          assert.deepStrictEqual(w.history.state.workbench, wbEntry, 'R3-09 A: 重挂重读后仍完整保留 history.state.workbench');

          // 场景 B（切出再切回 + 触发「清除本机的这份偏好 / 重置查看偏好」）：
          // 此时 history.state.trialAdoptionHistory 已重新写入 -> 模拟 replaceState 与 localStorage.setItem 暂时失败 ->
          // 选「历史版」落入内存回退 -> 切出到「批次对比」-> 恢复两者 -> 点「清除本机的这份偏好」-> 再切回「采用记录」默认无票重读
          assert(w.history.state && w.history.state.trialAdoptionHistory, 'R3-09 B: 正常重读后 history.state.trialAdoptionHistory 已重新写入');
          w.history.replaceState = () => {
            const err = new Error('The operation is insecure.');
            err.name = 'SecurityError';
            throw err;
          };
          w.localStorage.setItem = () => { throw new Error('QuotaExceededError'); };
          statusSelect().props.onChange({ target: { value: 'historical' } });
          await r309Mount.settle();
          assert.strictEqual(r309Queries.at(-1).status, 'historical', 'R3-09 B: 已再次选为 historical 并写入内存回退');
          click(findTab('批次对比'));
          await r309Mount.settle();
          assert(button(r309Mount.tree, '清除本机的这份偏好'), 'R3-09 B: 查看偏好写入失败后显示「清除本机的这份偏好」');
          w.history.replaceState = statefulReplace;
          w.localStorage.setItem = prevSetItem;
          click(button(r309Mount.tree, '清除本机的这份偏好'));
          await r309Mount.settle();
          assert.strictEqual(w.history.state.trialAdoptionHistory, undefined, 'R3-09 B: 重置查看偏好后 history.state.trialAdoptionHistory 必须移除');
          assert.deepStrictEqual(w.history.state.workbench, wbEntry, 'R3-09 B: 重置查看偏好时必须保留 history.state.workbench');
          const queriesBeforeReenter = r309Queries.length;
          click(findTab('采用记录'));
          await r309Mount.settle();
          assert.strictEqual(r309Queries.length, queriesBeforeReenter + 1, 'R3-09 B: 切回采用记录触发新读取');
          assert.strictEqual(r309Queries.at(-1).status, 'all', 'R3-09 B: 切回采用记录必须使用默认 status=all（内存回退已清）');
          assert.strictEqual(r309Queries.at(-1).page, '1', 'R3-09 B: 切回采用记录必须使用 page=1');
          assert.strictEqual(r309Queries.at(-1).snapshot_ref, undefined, 'R3-09 B: 切回采用记录绝不携带旧 snapshot_ref');
        } finally {
          w.history.replaceState = prevReplaceState;
          w.history.state = prevState;
          w.localStorage.setItem = prevSetItem;
          r309Mount.unmount();
        }
      }

      // 20) R5-A7：甘特区与结果区同页挂载同一已存方案时的「清除本机的这份偏好」正交状态机：
      //     ① removeItem 失败时甘特/结果两区均只报偏好清除失败，绝不清页签/historical 筛选，绝不触发默认筛选 GET；
      //     ② removeItem 成功但 history.replaceState 失败时，本机偏好已清，结果区保留内存页签与 historical 且单独报本页页签记录清除失败；
      //     ③ 两者皆成功时，点击甘特区「清除本机的这份偏好」同步清空两区 pending/local 回退与 TrialAdoptionHistoryState 页签/筛选，回默认 delivery 并使后续切回 adoptions 以 status=all 无旧票重读。
      {
        h.setStub('TrialGantt.jsx', undefined);
        const TrialAdoptionHistoryState = h.module('TrialAdoptionHistoryState.js').TrialAdoptionHistoryState;
        const r5a7ScenarioRef = h.reference(1920);
        const r5a7Scenario = mkSavedScenario({ scenario_ref: r5a7ScenarioRef, name: 'R5-A7 双区重置方案' });
        let r5a7PrefKey = null;
        const r5a7Queries = [];
        let r5a7SnapSeq = 0;
        h.serve({
          'GET /api/workbench/v1/trial/scenarios/*/adoption-history': call => {
            r5a7Queries.push({ ...call.query });
            r5a7SnapSeq += 1;
            return h.route.envelope({
              source: {
                scenario_ref: r5a7ScenarioRef, draft_ref: d1, base: { plan_ref: p1 },
                base_identity: { kind: 'official', plan_ref: p1, version: 1, display_name: '正式采用方案' },
                baseline: { plan_ref: p1, version: 1 }, saved_by: '王工', saved_at: '2026-10-10T09:00:00', save_request_key: 'k'.repeat(32),
              },
              total_adoptions: 0, items: [],
              page: { number: 1, size: Number(call.query.size || 20), total: 0, pages: 1 },
            }, { snapshot_ref: ('B' + String(r5a7SnapSeq)).padEnd(32, '0'), as_of: '2026-10-10T09:00:00' });
          },
        });
        const prevReplaceState = w.history.replaceState, prevHistState = w.history.state;
        const prevSetItem = w.localStorage.setItem, prevRemoveItem = w.localStorage.removeItem;
        const wbEntry = { view: 'trial', context: { scenario_ref: r5a7ScenarioRef } };
        w.history.replaceState = next => { w.history.state = next; };
        w.history.replaceState({ workbench: wbEntry }, '', w.location.href);
        const DualHost = () => w.React.createElement('div', null,
          w.React.createElement(TrialGantt, { data: r5a7Scenario, selected: null, onInspect() {}, detailsOpen: false, onToggleDetails() {} }),
          w.React.createElement(TrialResults.Results, { data: r5a7Scenario, adoptions: 0, onSelect() {} })
        );
        const dualMount = h.mount(DualHost, {});
        const boardNode = h.walk(dualMount.tree).find(n => n.props && n.props.className === 'tt-board');
        boardNode.dom.querySelector = sel => sel === '.tt-corner' ? { getBoundingClientRect: () => ({ width: 200 }) } : null;
        const findTab = label => h.walk(dualMount.tree).find(n => n.type === 'button' && n.props.role === 'tab' && visible(n).startsWith(label));
        const statusSelect = () => h.walk(dualMount.tree).find(n => n.type === 'select' && n.props['aria-label'] === '采用状态');
        const ganttSearch = () => h.walk(dualMount.tree).find(n => n.type === 'input' && n.props['aria-label'] === '搜索试调工序');
        const clearPrefBtn = aria => h.walk(dualMount.tree).find(n => n.type === 'button' && n.props['aria-label'] === aria);
        try {
          await dualMount.settle();
          // 切到采用记录 + historical，并在 localStorage 写入合法偏好
          const r5a7Mark = w.localStorage.writes.length;
          click(findTab('采用记录'));
          await dualMount.settle();
          r5a7PrefKey = prefKeyWrittenSince(r5a7Mark);
          statusSelect().props.onChange({ target: { value: 'historical' } });
          await dualMount.settle();
          assert.strictEqual(r5a7Queries.at(-1).status, 'historical');
          assert(w.localStorage.getItem(r5a7PrefKey), 'R5-A7: 前置已写入本机偏好键');

          // 制造两区 pending + 偏好报错（显示两区的「清除本机的这份偏好」按钮）
          w.localStorage.setItem = () => { throw new Error('QuotaExceededError'); };
          ganttSearch().props.onChange({ target: { value: '未保存搜索' } });
          await dualMount.settle();
          click(findTab('资源占用'));
          await dualMount.settle();
          click(findTab('采用记录'));
          await dualMount.settle();
          assert(clearPrefBtn('清除试调甘特查看偏好'), 'R5-A7: 甘特区露出清除偏好按钮');
          assert(clearPrefBtn('清除试调结果查看偏好'), 'R5-A7: 结果区露出清除偏好按钮');

          // ① localStorage.removeItem 失败：点结果区按钮，绝不清页签/historical 筛选，绝不触发额外 GET！
          w.localStorage.removeItem = () => { throw new Error('remove blocked'); };
          const queriesBeforeRemoveFail = r5a7Queries.length;
          click(clearPrefBtn('清除试调结果查看偏好'));
          await dualMount.settle();
          assert(visible(dualMount.tree).includes('查看偏好清除失败，请重试。'), 'R5-A7①: removeItem 失败展示偏好清除失败提示');
          assert.strictEqual(r5a7Queries.length, queriesBeforeRemoveFail, 'R5-A7①: removeItem 失败绝不递增 clearSeq 触发额外 GET');
          assert.strictEqual(statusSelect().props.value, 'historical', 'R5-A7①: removeItem 失败保留 adoptions 与 historical 筛选');
          assert.strictEqual(TrialAdoptionHistoryState.restore(r5a7ScenarioRef).status, 'historical', 'R5-A7①: removeItem 失败不调用 H.clear');
          assert(w.localStorage.getItem(r5a7PrefKey), 'R5-A7①: 本机偏好键仍在');

          // ② localStorage.removeItem 成功，但 history.replaceState 抛 SecurityError：
          //    点击甘特区「清除本机的这份偏好」-> 本机偏好已删且双区偏好错误消失，结果区保留内存页签与 historical 筛选并单独报本页页签记录清除失败！
          w.localStorage.removeItem = prevRemoveItem;
          w.localStorage.setItem = prevSetItem;
          w.history.replaceState = () => { const err = new Error('The operation is insecure.'); err.name = 'SecurityError'; throw err; };
          const queriesBeforeReplaceFail = r5a7Queries.length;
          click(clearPrefBtn('清除试调甘特查看偏好'));
          await dualMount.settle();
          assert.strictEqual(w.localStorage.getItem(r5a7PrefKey), null, 'R5-A7②: localStorage 偏好键已成功删除');
          assert(!clearPrefBtn('清除试调甘特查看偏好'), 'R5-A7②: 甘特区偏好报错已清除');
          assert(!clearPrefBtn('清除试调结果查看偏好'), 'R5-A7②: 结果区偏好报错已同步清除');
          assert.strictEqual(ganttSearch().props.value, '', 'R5-A7②: 甘特区 pending 搜索词已清空');
          assert(visible(dualMount.tree).includes('本页试调页签记录清除失败，请重试。'), 'R5-A7②: 单独展示本页页签记录清除失败提示');
          assert(button(dualMount.tree, '清除本页页签记录'), 'R5-A7②: 提供单独重试按钮');
          assert.strictEqual(r5a7Queries.length, queriesBeforeReplaceFail, 'R5-A7②: replaceState 失败不递增 clearSeq 重发 GET');
          assert.strictEqual(statusSelect().props.value, 'historical', 'R5-A7②: 保留内存中的 adoptions 与 historical 筛选');

          // ③ 恢复 history.replaceState，再在甘特区写入 pending 搜索词并在结果区保留 historical 状态 -> 点甘特区「清除本机的这份偏好」：
          //    双区 pending/local 与本页 TrialAdoptionHistoryState 同步清零，回到默认 delivery，再进采用记录以 status=all 无旧票重读！
          w.history.replaceState = next => { w.history.state = next; };
          w.localStorage.setItem = () => { throw new Error('QuotaExceededError'); };
          ganttSearch().props.onChange({ target: { value: '另一未保存词' } });
          await dualMount.settle();
          assert.strictEqual(ganttSearch().props.value, '另一未保存词');
          w.localStorage.setItem = prevSetItem;
          click(clearPrefBtn('清除试调甘特查看偏好'));
          await dualMount.settle();
          assert.strictEqual(w.localStorage.getItem(r5a7PrefKey), null, 'R5-A7③: 本机偏好键已清空');
          assert.strictEqual(ganttSearch().props.value, '', 'R5-A7③: 甘特区 pending 与输入已清空');
          assert.strictEqual(w.history.state.trialAdoptionHistory, undefined, 'R5-A7③: 点甘特区清除同步清掉 history.state.trialAdoptionHistory');
          assert.deepStrictEqual(w.history.state.workbench, wbEntry, 'R5-A7③: 保留 history.state.workbench');
          assert.strictEqual(statusSelect(), undefined, 'R5-A7③: 结果区已同步回到默认批次对比页签');
          const queriesBeforeReenterA7 = r5a7Queries.length;
          click(findTab('采用记录'));
          await dualMount.settle();
          assert.strictEqual(r5a7Queries.length, queriesBeforeReenterA7 + 1, 'R5-A7③: 重新进入采用记录触发默认筛选读取');
          assert.strictEqual(r5a7Queries.at(-1).status, 'all', 'R5-A7③: 历史筛选已清为 status=all');
          assert.strictEqual(r5a7Queries.at(-1).page, '1', 'R5-A7③: 回到第一页');
          assert.strictEqual(r5a7Queries.at(-1).snapshot_ref, undefined, 'R5-A7③: 不带旧 snapshot_ref');
        } finally {
          w.history.replaceState = prevReplaceState;
          w.history.state = prevHistState;
          w.localStorage.setItem = prevSetItem;
          w.localStorage.removeItem = prevRemoveItem;
          w.localStorage.removeItem(r5a7PrefKey);
          dualMount.unmount();
        }
      }

      // 21) R5-A9：试调采用弹窗的经办人预填提示绑定本次开窗快照（不受跨标签页 storage 写入串味，且与脏判断同源）。
      {
        const handlerKey = 'aps_workbench_handler_v1';
        const prevHandlerVal = w.localStorage.getItem(handlerKey);
        const prevGetItem = w.localStorage.getItem;
        const a9ScenarioRef = h.reference(1930);
        const a9Scenario = mkSavedScenario({ scenario_ref: a9ScenarioRef, name: 'R5-A9 经办人记忆方案' });
        const a9Expiry = () => new Date(Date.now() + 15 * 60 * 1000).toISOString();
        h.serve({
          'POST /api/workbench/v1/trial/scenarios/*/adopt-preview': () => h.route.envelope({
            scenario_ref: a9ScenarioRef, draft_ref: d1, baseline: { plan_ref: p1, version: 1 },
            task_count: 2, scenario_task_count: 2,
            validation: { status: 'valid', can_adopt: true, issues: [] },
            write_context: { write_token: 'H'.repeat(32), expires_at: a9Expiry(), capabilities: { 'trial.scenario.adopt': true }, blocked_reasons: [] },
          }, { as_of: '2026-10-10T09:00:00' }),
        });
        const a9Prompts = [];
        const unsubA9 = WorkbenchGuards.subscribe(p => { if (p) a9Prompts.push(p); });
        w.localStorage.setItem(handlerKey, '钱工');
        const a9Mount = h.mount(TrialAdoptionAction, { data: a9Scenario, disabled: false, onAdopted() {}, onNavigate() {} });
        const opInput = () => h.walk(a9Mount.tree).find(n => n.type === 'input');
        try {
          await a9Mount.settle();
          click(button(a9Mount.tree, '采用方案'));
          await a9Mount.settle();
          assert.strictEqual(opInput().props.value, '钱工', 'R5-A9: 开窗按本机记忆预填钱工');
          assert(visible(a9Mount.tree).includes('已按本机上次填写的经办人预填，可以直接改。'), 'R5-A9: 开窗预填显示预填提示');

          // 用户手改为「顾工」-> 提示消失
          opInput().props.onChange({ target: { value: '顾工' } });
          await a9Mount.settle();
          assert(!visible(a9Mount.tree).includes('已按本机上次填写的经办人预填'), 'R5-A9: 手改经办人后隐藏预填提示');

          // 模拟另一标签页确收「顾工」写入 localStorage 并派发 storage 事件 -> 绝不得把用户手填的「顾工」误标为预填！
          w.localStorage.setItem(handlerKey, '顾工');
          w.dispatchEvent({ type: 'storage', key: handlerKey, newValue: '顾工' });
          await a9Mount.settle();
          assert(!visible(a9Mount.tree).includes('已按本机上次填写的经办人预填'), 'R5-A9: 跨标签写入顾工绝不得让当前窗误显示预填提示');

          // 此时点取消仍识别已偏离开窗初值「钱工」，弹离开确认；点取消留在窗内
          const promptsBeforeCancelA9 = a9Prompts.length;
          click(button(a9Mount.tree, '取消'));
          await a9Mount.settle();
          assert.strictEqual(a9Prompts.length, promptsBeforeCancelA9 + 1, 'R5-A9: 手填顾工偏离开窗初值钱工，关闭弹脏确认');
          WorkbenchGuards.resolvePrompt(a9Prompts.at(-1).id, false);
          await a9Mount.settle();

          // 用户手改回「钱工」-> 恢复预填提示且与 changed('钱工') === false 同源（直接关闭不弹脏确认）
          opInput().props.onChange({ target: { value: '钱工' } });
          await a9Mount.settle();
          assert(visible(a9Mount.tree).includes('已按本机上次填写的经办人预填，可以直接改。'), 'R5-A9: 手改回开窗初值钱工恢复预填提示');
          const promptsBeforeCleanClose = a9Prompts.length;
          click(button(a9Mount.tree, '取消'));
          await a9Mount.settle();
          assert.strictEqual(a9Prompts.length, promptsBeforeCleanClose, 'R5-A9: 改回开窗初值后直接关闭零脏确认');

          // 开窗读取 localStorage 抛错时展示读错提示且不预填
          w.localStorage.getItem = () => { throw new Error('storage denied'); };
          click(button(a9Mount.tree, '采用方案'));
          await a9Mount.settle();
          assert.strictEqual(opInput().props.value, '', 'R5-A9: 读错时不预填');
          assert(visible(a9Mount.tree).includes('本机经办人记忆无法读取，这次不预填。'), 'R5-A9: 开窗读错展示读错提示');
          click(button(a9Mount.tree, '取消'));
          await a9Mount.settle();
        } finally {
          w.localStorage.getItem = prevGetItem;
          if (prevHandlerVal === null) w.localStorage.removeItem(handlerKey);
          else w.localStorage.setItem(handlerKey, prevHandlerVal);
          unsubA9();
          a9Mount.unmount();
        }
      }
      // 22) R6-A9：单边报工缺人员时，试调「资源占用」页展示设备/人员汇总状态与人员资料缺口说明（不标为冲突）并保留已知设备明细行。
      {
        h.setStub('TrialGantt.jsx', undefined);
        const r6a9DraftRef = h.reference(1940);
        const r6a9Draft = {
          ...wsDraft,
          draft_ref: r6a9DraftRef,
          capacity: {
            start: '2026-10-10T08:00:00', end: '2026-10-10T12:00:00', state: 'partial',
            resource_common: {
              machine: { state: 'complete', unknown_workload_count: 0, issues: [] },
              operator: {
                state: 'unavailable', unknown_workload_count: 1,
                issues: [{ code: 'resource_identity_unknown', message: '保存任务缺少永久资源身份，资源汇总保留覆盖缺口。' }],
              },
            },
            resources: [{
              resource_type: 'machine', resource_ref: m1, state: 'available',
              arranged_hours: 2, occupied_hours: 2, overlap_hours: 0, available_hours: 8,
              available_occupied_hours: 2, outside_available_hours: 0, utilization: 0.25, segments: [],
              calendar: { windows: [], downtime_windows: [], normal_effective_hours: 8, urgent_effective_hours: 8, issues: [] },
              window_metrics: {
                available_hours: 8, occupied_hours: 2, utilization_ratio: 0.25, summed_load_hours: 2,
                overlap_hours: 0, demand_ratio: 0.25, state: 'complete', unknown_days: 0, issues: [],
              },
            }],
          },
        };
        const r6a9Mark = w.localStorage.writes.length;
        const r6a9Mount = h.mount(TrialResults.Results, { data: r6a9Draft, adoptions: 0, onSelect() {} });
        const findTab = label => h.walk(r6a9Mount.tree).find(n => n.type === 'button' && n.props.role === 'tab' && visible(n).startsWith(label));
        try {
          await r6a9Mount.settle();
          click(findTab('资源占用'));
          await r6a9Mount.settle();
          const summaryBox = h.walk(r6a9Mount.tree).find(n => n.props && n.props['aria-label'] === '资源汇总状态');
          const gapBox = h.walk(r6a9Mount.tree).find(n => n.props && n.props['aria-label'] === '资源资料缺口说明');
          const capTable = h.walk(r6a9Mount.tree).find(n => n.type === 'table' && n.props['aria-label'] === '资源占用');
          assert(summaryBox, 'R6-A9: 渲染资源汇总状态区');
          assert(visible(summaryBox).includes('设备汇总状态') && visible(summaryBox).includes('资料齐全'), 'R6-A9: 展示设备资料齐全汇总状态: ' + visible(summaryBox));
          assert(visible(summaryBox).includes('人员汇总状态') && visible(summaryBox).includes('资料待确认'), 'R6-A9: 展示人员资料待确认汇总状态: ' + visible(summaryBox));
          assert(gapBox && gapBox.props.role === 'status', 'R6-A9: 用 status 提示框展示资源资料缺口说明');
          assert(visible(gapBox).includes('保存任务缺少永久资源身份，资源汇总保留覆盖缺口。'), 'R6-A9: 展示人员缺口中文 message: ' + visible(gapBox));
          assert(!visible(gapBox).includes('冲突') && !h.walk(gapBox).some(n => n.props && n.props['data-issue-severity'] === 'blocker'),
            'R6-A9: 资料缺口不标为冲突: ' + visible(gapBox));
          assert(capTable && visible(capTable).includes('M1 · 合格车床'), 'R6-A9: 保留下方具名设备明细行: ' + (capTable && visible(capTable)));
        } finally {
          keysWrittenSince(r6a9Mark).forEach(key => w.localStorage.removeItem(key));
          r6a9Mount.unmount();
        }
      }

      // 23) R6-A10：双宿主初读失败 -> 甘特输入搜索词 -> 存储恢复后结果区刷新并切页签 -> 甘特搜索词不丢失并点击重试保存写回磁盘（含跨标签 storage 删键不清页签历史）。
      {
        h.setStub('TrialGantt.jsx', undefined);
        const TrialAdoptionHistoryState = h.module('TrialAdoptionHistoryState.js').TrialAdoptionHistoryState;
        const r6a10ScenarioRef = h.reference(1945);
        const r6a10Scenario = mkSavedScenario({ scenario_ref: r6a10ScenarioRef, name: 'R6-A10 双宿主偏好状态机方案' });
        const r6a10Mark = w.localStorage.writes.length;
        let r6a10PrefKey = null;
        const prevGetItem = w.localStorage.getItem, prevSetItem = w.localStorage.setItem;
        const prevReplaceState = w.history.replaceState, prevHistState = w.history.state;
        w.history.replaceState = next => { w.history.state = next; };
        w.history.replaceState({ workbench: { view: 'trial', context: { scenario_ref: r6a10ScenarioRef } } }, '', w.location.href);
        // 挂载前令 localStorage.getItem 抛错（模拟初读失败）
        w.localStorage.getItem = () => { throw new Error('storage read denied'); };
        const DualA10 = () => w.React.createElement('div', null,
          w.React.createElement(TrialGantt, { data: r6a10Scenario, selected: null, onInspect() {}, detailsOpen: false, onToggleDetails() {} }),
          w.React.createElement(TrialResults.Results, { data: r6a10Scenario, adoptions: 0, onSelect() {} })
        );
        const a10Mount = h.mount(DualA10, {});
        const boardNode = h.walk(a10Mount.tree).find(n => n.props && n.props.className === 'tt-board');
        boardNode.dom.querySelector = sel => sel === '.tt-corner' ? { getBoundingClientRect: () => ({ width: 200 }) } : null;
        const ganttSearch = () => h.walk(a10Mount.tree).find(n => n.type === 'input' && n.props['aria-label'] === '搜索试调工序');
        const prefBtn = aria => h.walk(a10Mount.tree).find(n => n.type === 'button' && n.props['aria-label'] === aria);
        const findTab = label => h.walk(a10Mount.tree).find(n => n.type === 'button' && n.props.role === 'tab' && visible(n).startsWith(label));
        try {
          await a10Mount.settle();
          assert.strictEqual(ganttSearch().props.value, '', 'R6-A10: 初读失败以默认值作为显示基底');
          assert.strictEqual(visible(prefBtn('刷新试调甘特查看偏好')), '刷新偏好', 'R6-A10: 甘特初读失败提示刷新偏好');
          assert.strictEqual(visible(prefBtn('刷新试调结果查看偏好')), '刷新偏好', 'R6-A10: 结果初读失败提示刷新偏好');

          // 甘特在初读失败期间输入搜索词「细磨」-> 立刻记入 pending 且保留显示值，按钮切为「重试保存偏好」
          ganttSearch().props.onChange({ target: { value: '细磨' } });
          await a10Mount.settle();
          assert.strictEqual(ganttSearch().props.value, '细磨', 'R6-A10: 初读失败期间输入搜索词立刻生效');
          assert.strictEqual(visible(prefBtn('刷新试调甘特查看偏好')), '重试保存偏好', 'R6-A10: 输入后甘特进入待存 pending 态');

          // 存储恢复 -> 结果区刷新偏好并切到「资源占用」页签广播完整偏好
          w.localStorage.getItem = prevGetItem;
          click(prefBtn('刷新试调结果查看偏好'));
          await a10Mount.settle();
          assert(!prefBtn('刷新试调结果查看偏好'), 'R6-A10: 结果区刷新偏好后清错');
          click(findTab('资源占用'));
          await a10Mount.settle();
          r6a10PrefKey = prefKeyWrittenSince(r6a10Mark);
          assert.strictEqual(JSON.parse(w.localStorage.getItem(r6a10PrefKey)).preferences.result_tab, 'capacity', 'R6-A10: 结果区已写回 result_tab=capacity');
          // 关键断言：兄弟广播绝不得覆盖甘特待存的搜索词「细磨」，且保留「重试保存偏好」与尚未保存提示！
          assert.strictEqual(ganttSearch().props.value, '细磨', 'R6-A10: 兄弟区广播绝不得覆盖甘特 pending 搜索词');
          assert.strictEqual(visible(prefBtn('刷新试调甘特查看偏好')), '重试保存偏好', 'R6-A10: 甘特保留重试保存偏好入口');
          assert(visible(a10Mount.tree).includes('本次查看偏好尚未保存，本页选择已保留。'), 'R6-A10: 甘特提示尚未保存');

          // 点击甘特「重试保存偏好」-> 读取磁盘最新基底(capacity)叠上 pending(query=细磨) 写回磁盘！
          click(prefBtn('刷新试调甘特查看偏好'));
          await a10Mount.settle();
          assert(!prefBtn('刷新试调甘特查看偏好'), 'R6-A10: 重试保存成功后清除甘特提示');
          const savedPref = JSON.parse(w.localStorage.getItem(r6a10PrefKey)).preferences;
          assert.strictEqual(savedPref.query, '细磨', 'R6-A10: 磁盘写回保留搜索词细磨');
          assert.strictEqual(savedPref.result_tab, 'capacity', 'R6-A10: 磁盘写回同时保留结果区页签 capacity');

          // 跨标签 storage 外部删键：被动重读回默认基底，但绝不清本页 TrialAdoptionHistoryState 历史导航
          assert.strictEqual(TrialAdoptionHistoryState.readTabEntry(r6a10ScenarioRef).tab, 'capacity', 'R6-A10: 前置已记住本页 capacity 页签');
          w.localStorage.removeItem(r6a10PrefKey);
          w.dispatchEvent({ type: 'storage', key: r6a10PrefKey, newValue: null });
          await a10Mount.settle();
          assert.strictEqual(ganttSearch().props.value, '', 'R6-A10: 外部 storage 删键被动重读回默认搜索词');
          assert.strictEqual(TrialAdoptionHistoryState.readTabEntry(r6a10ScenarioRef).tab, 'capacity', 'R6-A10: 外部 storage 删键不清本页页签历史导航');
          // A8：搜索框与本机存储的搜索词同用 200 字上限：200 字照常恢复，201 字按偏好无效提示，页面保留原搜索词。
          assert.strictEqual(ganttSearch().props.maxLength, 200, 'A8: 试调搜索框限 200 字');
          const storeQuery = query => {
            const raw = JSON.stringify({ schema_version: 1, kind: 'scenario', ref: r6a10ScenarioRef, preferences: { ...savedPref, query } });
            w.localStorage.setItem(r6a10PrefKey, raw);
            w.dispatchEvent({ type: 'storage', key: r6a10PrefKey, newValue: raw });
          };
          storeQuery('磨'.repeat(200));
          await a10Mount.settle();
          assert.strictEqual(ganttSearch().props.value, '磨'.repeat(200), 'A8: 200 字搜索词照常从本机存储恢复');
          storeQuery('磨'.repeat(201));
          await a10Mount.settle();
          assert.strictEqual(ganttSearch().props.value, '磨'.repeat(200), 'A8: 201 字存储不被读入，页面保留原搜索词');
          assert(visible(a10Mount.tree).includes('试调查看偏好的项或格式无效，原记录没有被覆盖。'), 'A8: 201 字存储按偏好无效提示');
        } finally {
          w.localStorage.getItem = prevGetItem;
          w.localStorage.setItem = prevSetItem;
          w.history.replaceState = prevReplaceState;
          w.history.state = prevHistState;
          w.localStorage.removeItem(r6a10PrefKey);
          a10Mount.unmount();
        }
      }

      // 24) R6-A11：采用弹窗三种结果态（一步采用直接确收、草稿已放弃后经原请求键重放确收、已存方案确收）均不再渲染提交前将来时说明与“保持可继续试调”。
      {
        const r6a11Expiry = () => new Date(Date.now() + 15 * 60 * 1000).toISOString();
        const futureNotes = [
          '将在一次确认中保存为独立试调方案并发布为新一版正式计划',
          '当前试调草稿保留供另存对比，不能再次直接采用',
          '将完整试调方案采用为新一版正式计划',
          '恢复旧安排需重新排产并采用',
        ];
        const assertNoFutureNotes = (txt, label) => {
          for (const phrase of futureNotes) {
            assert(!txt.includes(phrase), `${label}: 结果态不得残留提交前将来时说明(${phrase}): ${txt}`);
          }
        };
        const r6d1 = h.reference(1951), r6d2 = h.reference(1952), r6s1 = h.reference(1953), r6p2 = h.reference(1954);
        const mkA11Draft = (draftRef, status = 'editing') => ({
          ...wsDraft, draft_ref: draftRef, revision: 1, status,
          write_context: status === 'editing'
            ? { write_token: 'A'.repeat(32), expires_at: r6a11Expiry(), capabilities: { 'trial.save': true, 'trial.discard': true, 'trial.change': true }, blocked_reasons: [] }
            : { write_token: null, expires_at: null, capabilities: { 'trial.save': false, 'trial.discard': false, 'trial.change': false }, blocked_reasons: [{ code: 'draft_closed', message: '该草稿已明确放弃，只能读取原记录。' }] },
        });
        let replayAdoptMode = '503';
        h.serve({
          'POST /api/workbench/v1/trial/drafts/*/save-and-adopt-preview': call => {
            const draftRef = call.path.split('/').slice(-2, -1)[0];
            return h.route.envelope({
              draft_ref: draftRef, baseline: { plan_ref: p1, version: 1 },
              task_count: 2,
              impact_summary: { red: 0, orange: 0, yellow: 0, green: 1, neutral: 1 },
              validation: { status: 'valid', can_adopt: true, issues: [] },
              write_context: { write_token: 'B'.repeat(32), expires_at: r6a11Expiry(), capabilities: { 'trial.save_and_adopt': true }, blocked_reasons: [] },
            }, { as_of: '2026-10-10T09:00:00' });
          },
          'POST /api/workbench/v1/trial/drafts/*/save-and-adopt': call => {
            const draftRef = call.path.split('/').slice(-2, -1)[0];
            if (draftRef === r6d2 && replayAdoptMode === '503') {
              return h.route.json(h.route.failure('server_busy', '系统正忙，结果尚未确认。', { retryable: true }), 503);
            }
            return {
              ok: true, schema_version: 1, result: 'committed', receipt_ref: 'e'.repeat(32), replayed: draftRef === r6d2, warnings: [],
              data: { scenario_ref: r6s1, scenario_name: call.body.input.name, official_plan: { plan_ref: r6p2, version: 2 }, row_count: 2 },
            };
          },
          'POST /api/workbench/v1/trial/scenarios/*/adopt-preview': () => h.route.envelope({
            scenario_ref: r6s1, draft_ref: d1, baseline: { plan_ref: p1, version: 1 },
            task_count: 2, scenario_task_count: 2,
            validation: { status: 'valid', can_adopt: true, issues: [] },
            write_context: { write_token: 'C'.repeat(32), expires_at: r6a11Expiry(), capabilities: { 'trial.scenario.adopt': true }, blocked_reasons: [] },
          }, { as_of: '2026-10-10T09:00:00' }),
          'POST /api/workbench/v1/trial/scenarios/*/adopt': () => ({
            ok: true, schema_version: 1, result: 'committed', receipt_ref: 'f'.repeat(32), replayed: false, warnings: [],
            data: { scenario_ref: r6s1, official_plan: { plan_ref: r6p2, version: 2 }, row_count: 2 },
          }),
        });
        const modalBody = tree => h.walk(tree).find(n => n.props && n.props.className && n.props.className.includes('ta-body'));
        // ① 一步采用直接确收；#31：「查看已保存方案」打开回执里确收的方案编号。
        const openedScenarios = [];
        const d1Mount = h.mount(TrialAdoptionAction, {
          data: mkA11Draft(r6d1, 'editing'), disabled: false, beforeOpen: async () => true,
          onReloadDraft: async () => mkA11Draft(r6d1, 'editing'), onAdopted() {}, onNavigate() {}, onOpenScenario: ref => openedScenarios.push(ref),
        });
        try {
          await d1Mount.settle();
          click(button(d1Mount.tree, '保存并正式采用'));
          await d1Mount.settle();
          assert(visible(modalBody(d1Mount.tree)).includes('将在一次确认中保存为独立试调方案并发布为新一版正式计划'), 'R6-A11①: 提交前显示一步采用诚实说明');
          h.walk(modalBody(d1Mount.tree)).filter(n => n.type === 'input')[0].props.onChange({ target: { value: '直接确收方案' } });
          await d1Mount.settle();
          h.walk(modalBody(d1Mount.tree)).filter(n => n.type === 'input')[1].props.onChange({ target: { value: '王工' } });
          await d1Mount.settle();
          click(button(d1Mount.tree, '确认保存并采用'));
          await d1Mount.settle();
          const resText = visible(modalBody(d1Mount.tree));
          assert(resText.includes('已保存方案《直接确收方案》并正式采用'), 'R6-A11①: 展示完成回执: ' + resText);
          assertNoFutureNotes(resText, 'R6-A11① 一步采用直接确收');
          click(button(d1Mount.tree, '查看已保存方案'));
          assert.deepStrictEqual(openedScenarios, [r6s1], '#31: 一步采用结果按回执确收的方案编号打开');
        } finally {
          d1Mount.unmount();
        }
        // ② 一步采用 503 未决 -> 草稿在另一标签页放弃（draftClosed=true）-> 经原请求键重放确收
        const d2Props = {
          data: mkA11Draft(r6d2, 'editing'), disabled: false, beforeOpen: async () => true,
          onReloadDraft: async () => mkA11Draft(r6d2, 'discarded'), onAdopted() {}, onNavigate() {}, onOpenScenario() {},
        };
        const d2Mount = h.mount(TrialAdoptionAction, d2Props);
        try {
          await d2Mount.settle();
          click(button(d2Mount.tree, '保存并正式采用'));
          await d2Mount.settle();
          h.walk(modalBody(d2Mount.tree)).filter(n => n.type === 'input')[0].props.onChange({ target: { value: '重放确收方案' } });
          await d2Mount.settle();
          h.walk(modalBody(d2Mount.tree)).filter(n => n.type === 'input')[1].props.onChange({ target: { value: '王工' } });
          await d2Mount.settle();
          click(button(d2Mount.tree, '确认保存并采用'));
          await d2Mount.settle();
          assert(button(d2Mount.tree, '重试核对上次结果'), 'R6-A11②: 503 进入未决态');
          // 宿主草稿刷新为 discarded（draftClosed=true）
          d2Mount.render({ ...d2Props, data: mkA11Draft(r6d2, 'discarded') });
          await d2Mount.settle();
          replayAdoptMode = 'ok';
          click(button(d2Mount.tree, '重试核对上次结果'));
          await d2Mount.settle();
          const resText = visible(modalBody(d2Mount.tree));
          assert(resText.includes('已保存方案《重放确收方案》并正式采用'), 'R6-A11②: 重放确收成功: ' + resText);
          assertNoFutureNotes(resText, 'R6-A11② 草稿已放弃后重放确收');
        } finally {
          d2Mount.unmount();
        }
        // ③ 已存方案采用确收
        const s1Mount = h.mount(TrialAdoptionAction, {
          data: mkSavedScenario({ scenario_ref: r6s1, name: '已存采用方案' }), disabled: false, onAdopted() {}, onNavigate() {},
        });
        try {
          await s1Mount.settle();
          click(button(s1Mount.tree, '采用方案'));
          await s1Mount.settle();
          assert(visible(modalBody(s1Mount.tree)).includes('将完整试调方案采用为新一版正式计划'), 'R6-A11③: 提交前显示已存方案将来时说明');
          h.walk(modalBody(s1Mount.tree)).find(n => n.type === 'input').props.onChange({ target: { value: '王工' } });
          await s1Mount.settle();
          click(button(s1Mount.tree, '确认正式采用'));
          await s1Mount.settle();
          const resText = visible(modalBody(s1Mount.tree));
          assert(resText.includes('已确认：这次生成正式计划第 2 版，共 2 道工序。'), 'R6-A11③: 已存方案确收成功: ' + resText);
          assert(!button(s1Mount.tree, '查看已保存方案'), '#31: 已存方案采用不再给「查看已保存方案」');
          assertNoFutureNotes(resText, 'R6-A11③ 已存方案确收');
        } finally {
          s1Mount.unmount();
        }
      }

      // 25) D.1：TrialDetails 背景只读卡（operation_identity_changed / batch_withdrawn）第二份执行依据标题显示「建草稿时的报工记录」，有效卡保持原口径。
      {
        h.setStub('TrialDetails.jsx', undefined);
        h.setStub('TrialGantt.jsx', Object.assign(() => null, { resourceNames: () => r => r, drawableResourceLanes: () => ({ batch: new Set(), machine: new Set(), operator: new Set() }) }));
        const execSample = {
          target_quantity: 10, known_completed_quantity: 2, remaining_quantity: 8,
          execution_state: 'partial', data_quality: 'complete', target_basis: 'batch',
        };
        const bgTask = {
          ...warnTask, task_ref: h.reference(1961), row_ref: h.reference(1961), changed: false, change_kind: 'unchanged',
          execution_at_creation: execSample, execution: execSample,
          edit_context: { can_change: false, blocked_reasons: [{ code: 'batch_withdrawn', message: '该批次已撤出正式计划，只作背景参考。' }] },
          operation_effort: { ...warnTask.operation_effort, counted_in_after: false, frozen_reason: { code: 'batch_withdrawn', message: '所在批次已撤出，当前侧显示建草稿时冻结记录，不计入当前汇总。' } },
        };
        const activeTask = {
          ...blockTask, task_ref: h.reference(1962), row_ref: h.reference(1962),
          execution_at_creation: execSample, execution: execSample,
          edit_context: { can_change: true, blocked_reasons: [] },
        };
        const bgDraft = { ...wsDraft, tasks: [bgTask, activeTask] };
        const bgScenario = mkSavedScenario({
          tasks: [
            {
              ...bgTask,
              edit_context: { can_change: false, blocked_reasons: [...scenarioReadonlyEdit.blocked_reasons, { code: 'operation_identity_changed', message: '工序身份已变更，只作背景参考。' }] },
              operation_effort: { ...warnTask.operation_effort, counted_in_after: false, frozen_reason: { code: 'operation_identity_changed', message: '工序已删除或被替换，当前侧显示建草稿时冻结记录，不计入当前汇总。' } },
            },
            { ...activeTask, edit_context: scenarioReadonlyEdit },
          ],
        });
        const dummyCmds = { busy: false, unconfirmed: false, blocked: false, error: null, clearRejection() {} };
        const dummyBasis = { usable: () => true };
        const execTitles = (data, selected) => {
          const m = h.mount(TrialDetailsWithSession, {
            data, selected, commands: dummyCmds, basis: dummyBasis, onSelect() {},
            onRecheck: async () => {}, guardOwner: 'bg-exec-test',
            inspectFocus: { current: null }, onCollapse() {},
          });
          try {
            const sec = h.walk(m.tree).find(n => n.type === 'details' && visible(n).includes('执行依据'));
            return h.walk(sec).filter(n => n.type === 'h4').map(visible);
          } finally {
            m.unmount();
          }
        };
        assert.deepStrictEqual(execTitles(bgDraft, bgTask.task_ref), ['建草稿时的报工记录', '建草稿时的报工记录'], 'D.1: 草稿背景卡第二份执行依据标题为建草稿时的报工记录');
        assert.deepStrictEqual(execTitles(bgDraft, activeTask.task_ref), ['建草稿时的报工记录', '本次读取的报工记录'], 'D.1: 草稿有效卡第二份执行依据标题为本次读取的报工记录');
        assert.deepStrictEqual(execTitles(bgScenario, bgScenario.tasks[0].task_ref), ['建草稿时的报工记录', '建草稿时的报工记录'], 'D.1: 方案背景卡第二份执行依据标题为建草稿时的报工记录');
        assert.deepStrictEqual(execTitles(bgScenario, bgScenario.tasks[1].task_ref), ['建草稿时的报工记录', '保存方案时的报工记录'], 'D.1: 方案有效卡第二份执行依据标题为保存方案时的报工记录');
      }

      // 26) R7-A5 + R8-A5：资源详情、工种切换明细与工序详情区分「资料缺口」（中性 role=status，不标冲突）与真实排程/切换冲突（标冲突）；
      //     同机同工种重叠（events=[]）产出真实 arrangement_conflict，前端展示设备名与前后两道工序标签并提供双端独立跳转按钮（无「整体」死字）；缺工种用真实 process_type_unknown。
      {
        h.setStub('TrialDetails.jsx', undefined);
        h.setStub('TrialGantt.jsx', undefined);
        const r7a5DraftRef = h.reference(1971);
        const calGap = { code: 'calendar_unavailable', message: '部分日期班表未记录，可排时段按未知处理。' };
        const taskGap = { code: 'due_date_bytes', field: 'due_date', message: '批次交期原值类型异常。' };
        // 两道工序在同一台设备上相邻：前一道 09:00:30 完工、后一道 09:00:10 开工，只差几十秒的重叠要按秒写清（A11）。
        const gapTask = mkTask(h.reference(1972), h.reference(1973), 20, blockTask.issues,
          { data_gaps: [taskGap], start: '2026-10-10T08:30:00', end: '2026-10-10T09:00:30', changed: true, change_kind: 'trial_edit' });
        const overlapTask2 = mkTask(h.reference(1974), h.reference(1975), 30, blockTask.issues,
          { piece_id: 'A', start: '2026-10-10T09:00:10', end: '2026-10-10T10:00:00', changed: true, change_kind: 'trial_edit' });
        const chgConflict = {
          code: 'arrangement_conflict',
          message: '设备上的不同工序安排重叠，工种切换统计附冲突状态。',
          machine_ref: m1,
          previous_operation_ref: gapTask.operation_ref,
          next_operation_ref: overlapTask2.operation_ref,
          previous_row_ref: gapTask.row_ref,
          next_row_ref: overlapTask2.row_ref,
          machine_label: '合格车床',
          previous_segment_index: null, next_segment_index: null, previous_display_segment_index: null, next_display_segment_index: null,
          previous_start: gapTask.start, previous_end: gapTask.end,
          next_start: overlapTask2.start, next_end: overlapTask2.end,
        };
        // 原安排侧：背景实绩（无安排号）是不在本次试调任务里的一道范围外结案工序报过工的那一段，它与 overlapTask2 的原安排重叠。
        // 端点按原安排号定位：背景端只写工序编号、不给跳转（A6）；有安排号的一端跳到它自己的任务。
        const bgConflict = {
          code: 'arrangement_conflict',
          message: '设备上的不同工序安排重叠，工种切换统计附冲突状态。',
          machine_ref: m1,
          previous_operation_ref: h.reference(1976),
          next_operation_ref: overlapTask2.operation_ref,
          previous_row_ref: null,
          next_row_ref: overlapTask2.original.row_ref,
          machine_label: '合格车床',
          previous_segment_index: 0, next_segment_index: null, previous_display_segment_index: null, next_display_segment_index: null,
          previous_start: '2026-10-10T07:00:00', previous_end: '2026-10-10T08:30:00',
          next_start: overlapTask2.original.start, next_end: overlapTask2.original.end,
        };
        const bgEvent = {
          machine_ref: m1, machine_label: '合格车床', sequence: 1,
          previous_operation_ref: h.reference(1976), previous_row_ref: null, previous_type: '背景车削',
          next_operation_ref: overlapTask2.operation_ref, next_row_ref: overlapTask2.original.row_ref, next_type: '铣削',
          previous_end: '2026-10-10T09:00:30', next_start: '2026-10-10T09:00:10', overlap: true,
        };
        const chgGap = { code: 'process_type_unknown', message: '保存安排缺少实际工种身份，切换次数保留已知小计。' };
        const mkPrepMetric = () => ({ value: 0, known_subtotal: 0, state: 'complete', known_count: 1, unknown_count: 0, total_count: 1, reason: null });
        const prepMetricKeys = ['pending_setup_hours', 'scheduled_setup_hours', 'unplanned_setup_hours', 'deferred_setup_hours',
          'pending_processing_hours', 'scheduled_processing_hours', 'unplanned_processing_hours', 'deferred_processing_hours'];
        const prepSide = Object.fromEntries(prepMetricKeys.map(k => [k, mkPrepMetric()]));
        const prepDeltas = Object.fromEntries(prepMetricKeys.map(k => [k, { value: 0, reason: null }]));
        const prepRoleSide = Object.fromEntries(['retained', 'execution', 'completed'].map(role => [role, {
          count: 0, setup_standard_hours: mkPrepMetric(), processing_standard_hours: mkPrepMetric(), required_standard_hours: mkPrepMetric(),
        }]));
        const mkChangeSide = (issues, conflictCount, events) => ({
          count: conflictCount ? null : 0, known_count: 0, unknown_count: issues.some(i => i.code === 'process_type_unknown') ? 1 : 0,
          changed_machine_count: 0, conflict: conflictCount > 0, conflict_count: conflictCount,
          events, issues,
        });
        const r7a5Draft = {
          ...wsDraft,
          draft_ref: r7a5DraftRef,
          tasks: [gapTask, overlapTask2],
          capacity: {
            start: '2026-10-10T08:00:00', end: '2026-10-10T12:00:00', state: 'partial',
            resource_common: {
              machine: { state: 'partial', unknown_workload_count: 0, issues: [calGap] },
              operator: { state: 'complete', unknown_workload_count: 0, issues: [] },
            },
            resources: [{
              resource_type: 'machine', resource_ref: m1, state: 'partial',
              arranged_hours: 2, occupied_hours: 2, overlap_hours: 0, available_hours: null,
              available_occupied_hours: null, outside_available_hours: 0, utilization: null, segments: [],
              calendar: { windows: null, downtime_windows: [], normal_effective_hours: null, urgent_effective_hours: null, issues: [calGap] },
              window_metrics: {
                available_hours: null, occupied_hours: null, utilization_ratio: null, summed_load_hours: 2,
                overlap_hours: 0, demand_ratio: null, state: 'partial', unknown_days: 1, issues: [calGap],
              },
            }],
          },
          comparison: {
            ...wsDraft.comparison,
            preparation_common: { before: prepSide, after: prepSide, deltas: prepDeltas, role_totals: { before: prepRoleSide, after: prepRoleSide }, closed_out_operations: [] },
            changeover_common: {
              before: mkChangeSide([bgConflict, chgGap], 1, [bgEvent]),
              after: mkChangeSide([chgConflict, chgGap], 1, []),
            },
          },
        };
        const selectedRefs = [];
        const r7a5Mark = w.localStorage.writes.length;
        const r7a5Mount = h.mount(TrialResults.Results, { data: r7a5Draft, adoptions: 0, onSelect: ref => selectedRefs.push(ref) });
        const findTab = label => h.walk(r7a5Mount.tree).find(n => n.type === 'button' && n.props.role === 'tab' && visible(n).startsWith(label));
        try {
          await r7a5Mount.settle();
          // (a) 资源占用 -> 时段与计算详情：calGap 中性展示且仅出现 1 次，零 blocker/冲突标记
          click(findTab('资源占用'));
          await r7a5Mount.settle();
          const calDetail = h.walk(r7a5Mount.tree).find(n => n.type === 'details' && visible(n).includes('时段与计算详情'));
          const calBody = calDetail && h.walk(calDetail).find(n => n.props && n.props.className === 'tt-subtable');
          assert(calBody, 'R7-A5: 渲染资源时段与计算详情内容');
          const calText = h.text(calBody);
          assert.strictEqual(calText.split(calGap.message).length - 1, 1, 'R7-A5: 日历缺口只展示 1 次，不重复渲染 calendar.issues: ' + calText);
          assert(!h.walk(calBody).some(n => n.props && n.props['data-issue-severity']), 'R7-A5: 资源详情资料缺口不标为冲突/提示等级');
          assert(h.walk(calBody).some(n => n.props && n.props.role === 'status' && h.text(n).includes(calGap.message)), 'R7-A5: 资源详情用中性 role=status 展示资料缺口');
          // (b) 准备与切换 -> 工种切换明细：arrangement_conflict 标冲突并双端可跳转，process_type_unknown 中性展示
          click(findTab('准备与切换'));
          await r7a5Mount.settle();
          const sectionByTitle = title => h.walk(r7a5Mount.tree).find(n => n.type === 'section' && Array.isArray(n.children) && n.children.some(c => c && c.type === 'h4' && visible(c) === title));
          const afterSection = sectionByTitle('当前试调工种切换明细');
          assert(afterSection, 'R7-A5: 渲染当前试调工种切换明细');
          const conflictRows = h.walk(afterSection).filter(n => n.props && n.props['data-issue-severity'] === 'blocker');
          assert.strictEqual(conflictRows.length, 1, 'R7-A5: 仅 arrangement_conflict 标为冲突');
          const conflictTable = h.walk(afterSection).find(n => n.type === 'table' && n.props['aria-label'] === '约束问题');
          const conflictTableText = visible(conflictTable);
          assert(conflictTable && conflictTableText.includes(chgConflict.message) && !conflictTableText.includes(chgGap.message), 'R7-A5: 冲突表只收 arrangement_conflict，不混入资料缺口');
          assert(conflictTableText.includes('设备：合格车床') && !conflictTableText.includes('M1 · 合格车床'), 'A5: 换型冲突直接显示后端给出的设备名称，不按资源目录补名: ' + conflictTableText);
          const WorkbenchFormatMod = h.module('WorkbenchFormat.js').default;
          // A11：重叠说明与候选准备页同用 rangeParts().title，按秒写出两端起止，09:00:30 完工与 09:00:10 开工不会被抹成同一分钟。
          assert(conflictTableText.includes(WorkbenchFormatMod.rangeParts(chgConflict.previous_start, chgConflict.previous_end).title)
            && conflictTableText.includes(WorkbenchFormatMod.rangeParts(chgConflict.next_start, chgConflict.next_end).title)
            && conflictTableText.includes('09:00:30') && conflictTableText.includes('09:00:10'), 'A4/A11: 换型冲突按秒写出两端各自起止: ' + conflictTableText);
          assert(!conflictTableText.includes('整体'), 'R8-A5: 换型冲突彻底消除「整体」死字: ' + conflictTableText);
          const jumpBtns = h.walk(conflictTable).filter(n => n.type === 'button' && n.props['aria-label'] && n.props['aria-label'].startsWith('定位问题工序 '));
          assert.strictEqual(jumpBtns.length, 2, 'R8-A5: 同机重叠双端任务卡各渲染独立跳转按钮');
          click(jumpBtns[0]);
          click(jumpBtns[1]);
          assert.deepStrictEqual(selectedRefs, [gapTask.task_ref, overlapTask2.task_ref], 'R8-A5: 点击换型冲突双端按钮精确跳转各自 task_ref');
          // 原安排侧含背景无槽实绩冲突：背景端写工序编号加「背景实绩」（设备重叠表、换型事件表与工种切换 CSV 同一句），不给跳转；
          // 有槽端照常提供可点击跳转按钮，同样无「整体」
          const beforeSection = sectionByTitle('原安排工种切换明细');
          const beforeConflictTable = h.walk(beforeSection).find(n => n.type === 'table' && n.props['aria-label'] === '约束问题');
          const TrialContractMod = h.module('TrialContract.js').default;
          const bgEndText = '工序 ' + h.reference(1976) + '（背景实绩，无安排）';
          assert(visible(beforeConflictTable).includes(bgEndText) && !visible(beforeConflictTable).includes('整体'),
            'A6: 设备重叠表的背景端写工序编号加背景实绩且不出现整体: ' + visible(beforeConflictTable));
          const beforeJumpBtns = h.walk(beforeConflictTable).filter(n => n.type === 'button' && n.props['aria-label'] && n.props['aria-label'].startsWith('定位问题工序 '));
          assert.deepStrictEqual(beforeJumpBtns.map(n => n.props['aria-label']), ['定位问题工序 ' + TrialContractMod.taskLabel(overlapTask2)],
            'A6: 背景实绩端不给跳转，只给有原安排号的一端渲染跳转按钮');
          const beforeEventTable = h.walk(beforeSection).find(n => n.type === 'table' && n.props['aria-label'] === '原安排工种切换');
          const beforeEventBtns = h.walk(beforeEventTable).filter(n => n.type === 'button');
          assert.deepStrictEqual(beforeEventBtns.map(visible), ['铣削'], 'A6: 换型事件的背景端不给跳转，原安排端按原安排号跳转: ' + visible(beforeEventTable));
          assert(visible(beforeEventTable).includes('背景车削') && visible(beforeEventTable).includes(bgEndText),
            'A6: 换型事件的背景端写工种，并写与设备重叠表同一句背景端说明: ' + visible(beforeEventTable));
          assert(visible(beforeEventTable).includes('2026-10-10 09:00:30') && visible(beforeEventTable).includes('2026-10-10 09:00:10'), 'A11: 前序完工、后序开工按秒显示: ' + visible(beforeEventTable));
          selectedRefs.length = 0;
          click(beforeJumpBtns[0]);
          click(beforeEventBtns[0]);
          assert.deepStrictEqual(selectedRefs, [overlapTask2.task_ref, overlapTask2.task_ref], 'A6: 原安排侧按原安排号跳到对应任务');
          const gapStatus = h.walk(afterSection).find(n => n.props && n.props.role === 'status' && visible(n).includes(chgGap.message));
          assert(gapStatus && !visible(gapStatus).includes('冲突'), 'R7-A5: 切换资料缺口（process_type_unknown）走中性 ResourceControls.Issues 展示');
          // (c) TrialDetails 工序详情：task.issues 走工序约束冲突表，task.data_gaps 走中性资料缺口分节
          const detMount = h.mount(TrialDetailsWithSession, {
            data: r7a5Draft, selected: gapTask.task_ref,
            commands: { busy: false, unconfirmed: false, blocked: false, error: null, clearRejection() {} },
            basis: { usable: () => true }, onSelect() {}, onRecheck: async () => {},
            guardOwner: 'r7-a5-detail', inspectFocus: { current: null }, onCollapse() {},
          });
          try {
            const issueSec = h.walk(detMount.tree).find(n => n.type === 'section' && visible(n).includes('工序约束'));
            const gapSec = h.walk(detMount.tree).find(n => n.type === 'section' && visible(n).includes('资料缺口'));
            assert(issueSec && visible(issueSec).includes('设备冲突。') && !visible(issueSec).includes(taskGap.message), 'R7-A5: 工序约束只含排程约束，不含 data_gaps');
            assert(gapSec && h.walk(gapSec).some(n => n.props && n.props.role === 'status' && visible(n).includes(taskGap.message)), 'R7-A5: 资料缺口独立中性展示');
            assert(!h.walk(gapSec).some(n => n.props && n.props['data-issue-severity']), 'R7-A5: 工序资料缺口不标为冲突');
          } finally {
            detMount.unmount();
          }
          // A3：详情与「全部安排」表的设备、人员名称读任务两侧各自记下的名称（资源目录里 m1/o1 叫「合格车床」「合格员工」）；没记下名称的写「名称未填写」。
          const renamedTask = mkTask(h.reference(1977), h.reference(1978), 40, [], { machine_label: '建稿时车床', operator_label: null,
            original: { ...blockTask.original, row_ref: sourceRowOf(h.reference(1977)), machine_label: '来源车床', operator_label: '来源员工' } });
          const renamedDraft = { ...r7a5Draft, tasks: [renamedTask], comparison: { ...r7a5Draft.comparison, changeover_common: { before: mkChangeSide([], 0, []), after: mkChangeSide([], 0, []) } } };
          const factOf = (tree, label) => {
            const nodes = h.walk(tree), at = nodes.findIndex(n => n.type === 'dt' && visible(n) === label);
            return visible(nodes.slice(at + 1).find(n => n.type === 'dd'));
          };
          const renamedDetail = h.mount(TrialDetailsWithSession, {
            data: renamedDraft, selected: renamedTask.task_ref,
            commands: { busy: false, unconfirmed: false, blocked: false, error: null, clearRejection() {} },
            basis: { usable: () => true }, onSelect() {}, onRecheck: async () => {},
            guardOwner: 'a3-detail', inspectFocus: { current: null }, onCollapse() {},
          });
          try {
            assert.deepStrictEqual(['当前设备', '当前人员', '原设备', '原人员'].map(label => factOf(renamedDetail.tree, label)),
              ['建稿时车床', '名称未填写', '来源车床', '来源员工'], 'A3: 试调详情两侧名称读任务自带名称');
          } finally {
            renamedDetail.unmount();
          }
          const renamedResults = h.mount(TrialResults.Results, { data: renamedDraft, adoptions: 0, onSelect() {} });
          try {
            await renamedResults.settle();
            click(h.walk(renamedResults.tree).find(n => n.type === 'button' && n.props.role === 'tab' && visible(n).startsWith('全部安排')));
            await renamedResults.settle();
            const allTable = h.walk(renamedResults.tree).find(n => n.type === 'table' && visible(n).includes('建稿时车床'));
            assert(allTable && visible(allTable).includes('名称未填写') && !visible(allTable).includes('合格车床'), 'A3: 全部安排表读任务自带名称: ' + (allTable && visible(allTable)));
          } finally {
            renamedResults.unmount();
          }
        } finally {
          keysWrittenSince(r7a5Mark).forEach(key => w.localStorage.removeItem(key));
          r7a5Mount.unmount();
        }
      }

      // 27) R7-A6：已存方案按本机 localStorage 偏好自动打开 adoptions（初始 entry.tab=null）-> 首读成功（含 replaceState 失败走内存回退）
      //     后同步父组件 entry.tab='adoptions' -> 另一标签页删改 localStorage 不再打断本页正在查看的 adoptions！
      {
        const TrialAdoptionHistoryState = h.module('TrialAdoptionHistoryState.js').TrialAdoptionHistoryState;
        const r7a6ScenarioRef = h.reference(1975);
        const r7a6Scenario = mkSavedScenario({ scenario_ref: r7a6ScenarioRef, name: 'R7-A6 自动打开采用记录方案' });
        const prevReplaceState = w.history.replaceState, prevHistState = w.history.state;
        const wbEntry = { view: 'trial', context: { scenario_ref: r7a6ScenarioRef } };
        let r7a6PrefKey = null;
        for (const failReplace of [false, true]) {
          h.serve({
            'GET /api/workbench/v1/trial/scenarios/*/adoption-history': () => h.route.envelope({
              source: {
                scenario_ref: r7a6ScenarioRef, draft_ref: d1, base: { plan_ref: p1 },
                base_identity: { kind: 'official', plan_ref: p1, version: 1, display_name: '正式采用方案' },
                baseline: { plan_ref: p1, version: 1 }, saved_by: '王工', saved_at: '2026-10-10T09:00:00', save_request_key: 'k'.repeat(32),
              },
              total_adoptions: 0, items: [], page: { number: 1, size: 20, total: 0, pages: 1 },
            }, { snapshot_ref: 'A'.repeat(32), as_of: '2026-10-10T09:00:00' }),
          });
          // 先经结果区真实切到「采用记录」存下本机偏好，再清掉本页页签记录：重开时只有本机偏好能把页签带回采用记录。
          w.history.replaceState = next => { w.history.state = next; };
          w.history.state = { workbench: wbEntry };
          const seedMark = w.localStorage.writes.length;
          const seedMount = h.mount(TrialResults.Results, { data: r7a6Scenario, adoptions: 0, onSelect() {} });
          await seedMount.settle();
          click(h.walk(seedMount.tree).find(n => n.type === 'button' && n.props.role === 'tab' && visible(n) === '采用记录'));
          await seedMount.settle();
          seedMount.unmount();
          r7a6PrefKey = prefKeyWrittenSince(seedMark);
          TrialAdoptionHistoryState.clear(r7a6ScenarioRef);
          w.history.replaceState = failReplace
            ? () => { const err = new Error('The operation is insecure.'); err.name = 'SecurityError'; throw err; }
            : next => { w.history.state = next; };
          w.history.state = { workbench: wbEntry };
          assert.strictEqual(TrialAdoptionHistoryState.readTabEntry(r7a6ScenarioRef), null, 'R7-A6: 重开前本页没有页签记录（entry.tab=null）');
          const a6Mount = h.mount(TrialResults.Results, { data: r7a6Scenario, adoptions: 0, onSelect() {} });
          const findTab = label => h.walk(a6Mount.tree).find(n => n.type === 'button' && n.props.role === 'tab' && visible(n).startsWith(label));
          try {
            await a6Mount.settle();
            assert.strictEqual(findTab('采用记录').props['aria-selected'], true, 'R7-A6: 按本机偏好自动打开采用记录');
            // 另一标签页删除 localStorage 偏好并触发 storage 事件：本页仍保持在 adoptions 不跳回 delivery
            w.localStorage.removeItem(r7a6PrefKey);
            w.dispatchEvent({ type: 'storage', key: r7a6PrefKey, newValue: null });
            await a6Mount.settle();
            assert.strictEqual(findTab('采用记录').props['aria-selected'], true, `R7-A6(failReplace=${failReplace}): 跨标签删偏好后保持采用记录页签`);
            assert(h.walk(a6Mount.tree).find(n => n.type === 'select' && n.props['aria-label'] === '采用状态'), `R7-A6(failReplace=${failReplace}): 采用记录面板仍在挂载`);
          } finally {
            a6Mount.unmount();
            w.history.replaceState = prevReplaceState;
            w.history.state = prevHistState;
            w.localStorage.removeItem(r7a6PrefKey);
            TrialAdoptionHistoryState.clear(r7a6ScenarioRef);
          }
        }
      }

      // 28) R8-A8（替代原手工伪装 Dialog 夹具）：真实 TrialAdoptionAction + TrialAdoptionState + TrialAdoptionControls 一步采用预检+修订+未决重放链：
      //     验证：① unconfirmed 期间点「重新预检」在途显示「正在核对当前采用条件。」，点「重试核对上次结果」重放在途才显示「正在核对上次采用请求结果。」；
      //     ② unconfirmed 期间输入框显示冻结规范化载荷（名称/经办人已 trim、空白原因回显 ''）；
      //     ③ editLocked 时隐藏「可以直接改」预填提示，同时保留真实本机记忆读取失败提示；④ 弹窗内恒唯一页脚重放按钮。
      {
        const r8a8DraftRef = h.reference(1980);
        const r8a8Draft = { ...wsDraft, draft_ref: r8a8DraftRef, revision: 2 };
        const handlerKey = 'aps_workbench_handler_v1';
        const prevHandler = w.localStorage.getItem(handlerKey);
        const prevGetItem = w.localStorage.getItem;
        const postedBodies = [];
        let holdRecheck = null, holdReplay = null, postMode = '503';
        const mkPreviewEnv = (rev, tok) => h.route.envelope({
          draft_ref: r8a8DraftRef, expected_revision: rev, task_count: 2,
          baseline: { plan_ref: p1, version: 1 },
          impact_summary: { red: 0, orange: 0, yellow: 0, green: 0, neutral: 0 },
          validation: { can_adopt: true, issues: [] },
          write_context: { write_token: tok, expires_at: new Date(Date.now() + 15 * 60 * 1000).toISOString() },
        }, { as_of: '2026-10-10T09:00:00' });
        let previewCount = 0;
        h.serve({
          'POST /api/workbench/v1/trial/drafts/*/save-and-adopt-preview': () => {
            previewCount += 1;
            if (previewCount === 1) return mkPreviewEnv(2, 'T'.repeat(32));
            return new Promise((resolve, reject) => { holdRecheck = { resolve, reject }; });
          },
          'POST /api/workbench/v1/trial/drafts/*/save-and-adopt': call => {
            postedBodies.push(JSON.parse(JSON.stringify(call.body)));
            if (postMode === '503') return h.route.json(h.route.failure('service_unavailable', '本机服务暂时忙碌。', { retryable: true }), 503);
            return new Promise(resolve => {
              holdReplay = () => resolve({
                ok: true, schema_version: 1, result: 'committed', receipt_ref: 'e'.repeat(32), replayed: true, warnings: [],
                data: {
                  scenario_ref: h.reference(1981), scenario_name: call.body.input.name, row_count: 2,
                  official_plan: { plan_ref: h.reference(1982), version: 2 },
                },
              });
            });
          },
        });
        const unsubR8A8 = WorkbenchGuards.subscribe(p => { if (p) WorkbenchGuards.resolvePrompt(p.id, true); });
        w.localStorage.setItem(handlerKey, '王工');
        const r8a8Mount = h.mount(TrialAdoptionAction, {
          data: r8a8Draft, disabled: false, beforeOpen: async () => true,
          onReloadDraft: async () => r8a8Draft, onOpenScenario() {}, onAdopted() {}, onNavigate() {},
        });
        try {
          await r8a8Mount.settle();
          click(button(r8a8Mount.tree, '保存并正式采用'));
          await r8a8Mount.settle();
          assert(visible(r8a8Mount.tree).includes('已按本机上次填写的经办人预填，可以直接改。'), 'R8-A8: 可编辑态正常展示预填提示');
          const nameInput = () => h.walk(r8a8Mount.tree).find(n => n.type === 'input' && n.props['aria-label'] === '试调方案名称');
          const reasonInput = () => h.walk(r8a8Mount.tree).find(n => n.type === 'textarea');
          const handlerInput = () => h.walk(r8a8Mount.tree).find(n => n.type === 'input' && n.props['aria-label'] !== '试调方案名称');
          nameInput().props.onChange({ target: { value: '  方案八  ' } });
          await r8a8Mount.settle();
          reasonInput().props.onChange({ target: { value: '   ' } });
          await r8a8Mount.settle();
          handlerInput().props.onChange({ target: { value: '  王工  ' } });
          await r8a8Mount.settle();
          click(button(r8a8Mount.tree, '确认保存并采用'));
          await r8a8Mount.settle();
          // 进入未决态：验证唯一按钮、冻结规范化载荷显示、隐藏「可以直接改」
          const unconfRetry = h.walk(r8a8Mount.tree).filter(n => n.type === 'button' && visible(n) === '重试核对上次结果');
          assert.strictEqual(unconfRetry.length, 1, 'R8-A8: 未决态仅页脚唯一重放按钮');
          assert.strictEqual(button(r8a8Mount.tree, '确认保存并采用'), undefined);
          assert.strictEqual(nameInput().props.value, '方案八', 'R8-A8: 未决态名称输入框回显冻结规范化值');
          assert.strictEqual(reasonInput().props.value, '', 'R8-A8: 未决态省略原因回显空串');
          assert.strictEqual(handlerInput().props.value, '王工', 'R8-A8: 未决态经办人输入框回显冻结规范化值');
          assert(!visible(r8a8Mount.tree).includes('可以直接改'), 'R8-A8: editLocked 为真时不显示「可以直接改」');
          assert(visible(r8a8Mount.tree).includes('上次采用请求结果尚未确认，请点击「重试核对上次结果」按原请求继续核对。'));
          // 在未决态点击「重新预检」：在途顶部状态条必须显示「正在核对当前采用条件。」而非「正在核对上次采用请求结果。」
          click(button(r8a8Mount.tree, '重新预检'));
          await r8a8Mount.settle();
          const recheckText = visible(r8a8Mount.tree);
          assert(recheckText.includes('正在核对当前采用条件。'), 'R8-A8: 未决态重新预检在途必须显示「正在核对当前采用条件。」: ' + recheckText);
          assert(!recheckText.includes('正在核对上次采用请求结果。'), 'R8-A8: 未决态重新预检在途绝不能误报重放中: ' + recheckText);
          holdRecheck.resolve(h.route.json(h.route.failure('service_unavailable', '预检暂时不可用。'), 503));
          await r8a8Mount.settle();
          assert(visible(r8a8Mount.tree).includes('上次采用请求结果尚未确认，请点击「重试核对上次结果」按原请求继续核对。'));
          // 点击「重试核对上次结果」：重放在途顶部状态条才显示「正在核对上次采用请求结果。」
          postMode = 'hold';
          click(button(r8a8Mount.tree, '重试核对上次结果'));
          await r8a8Mount.settle();
          const replayText = visible(r8a8Mount.tree);
          assert(replayText.includes('正在核对上次采用请求结果。'), 'R8-A8: 点击重放在途显示「正在核对上次采用请求结果。」: ' + replayText);
          assert.strictEqual(postedBodies.length, 2);
          assert.deepStrictEqual(postedBodies[1], postedBodies[0], 'R8-A8: 重放原样携带冻结载荷与 request_key');
          holdReplay();
          await r8a8Mount.settle();
          assert(visible(r8a8Mount.tree).includes('已保存方案《方案八》并正式采用'), 'R8-A8: 重放确收后进入成功回执');
        } finally {
          unsubR8A8();
          r8a8Mount.unmount();
          w.localStorage.getItem = prevGetItem;
          if (prevHandler === null) w.localStorage.removeItem(handlerKey);
          else w.localStorage.setItem(handlerKey, prevHandler);
        }
        // 同步验证：本机经办人记忆真实读取失败时，即使 editLocked=true（未决态）仍保留读取失败提示
        let readFailPost = 0;
        h.serve({
          'POST /api/workbench/v1/trial/drafts/*/save-and-adopt-preview': () => mkPreviewEnv(2, 'U'.repeat(32)),
          'POST /api/workbench/v1/trial/drafts/*/save-and-adopt': () => {
            readFailPost += 1;
            return h.route.json(h.route.failure('service_unavailable', '暂时不可用。'), 503);
          },
        });
        w.localStorage.getItem = key => { if (key === handlerKey) throw new Error('SecurityError'); return prevGetItem.call(w.localStorage, key); };
        const memErrMount = h.mount(TrialAdoptionAction, {
          data: r8a8Draft, disabled: false, beforeOpen: async () => true,
          onReloadDraft: async () => r8a8Draft, onOpenScenario() {}, onAdopted() {}, onNavigate() {},
        });
        try {
          await memErrMount.settle();
          click(button(memErrMount.tree, '保存并正式采用'));
          await memErrMount.settle();
          const nameIn = h.walk(memErrMount.tree).find(n => n.type === 'input' && n.props['aria-label'] === '试调方案名称');
          nameIn.props.onChange({ target: { value: '读错保留方案' } });
          await memErrMount.settle();
          const handlerIn = h.walk(memErrMount.tree).find(n => n.type === 'input' && n.props['aria-label'] !== '试调方案名称');
          handlerIn.props.onChange({ target: { value: '李工' } });
          await memErrMount.settle();
          click(button(memErrMount.tree, '确认保存并采用'));
          await memErrMount.settle();
          assert.strictEqual(readFailPost, 1);
          assert(visible(memErrMount.tree).includes('本机经办人记忆无法读取，这次不预填。'), 'R8-A8: editLocked 时保留经办人记忆真实读取失败提示');
        } finally {
          memErrMount.unmount();
          w.localStorage.getItem = prevGetItem;
        }
      }

      // 29) R8-A3：准备表与准备 CSV 统一覆盖 tasks + unplanned_operations + closed_out_operations，无槽行纯文本无跳转按钮，冻结行标示原因与第 36 列「当前汇总口径」。
      {
        const TrialExport = h.module('TrialExport.js').TrialExport;
        const frozenMsg = '所在批次已撤出，当前侧显示建草稿时冻结记录，不计入当前汇总。';
        const mkPrepMetric = () => ({ value: 1, known_subtotal: 1, state: 'complete', known_count: 1, unknown_count: 0, total_count: 1, reason: null });
        const prepMetricKeys = ['pending_setup_hours', 'scheduled_setup_hours', 'unplanned_setup_hours', 'deferred_setup_hours',
          'pending_processing_hours', 'scheduled_processing_hours', 'unplanned_processing_hours', 'deferred_processing_hours'];
        const prepSide = Object.fromEntries(prepMetricKeys.map(k => [k, mkPrepMetric()]));
        const prepDeltas = Object.fromEntries(prepMetricKeys.map(k => [k, { value: 0, reason: null }]));
        const prepRoleSide = Object.fromEntries(['retained', 'execution', 'completed'].map(role => [role, {
          count: 0, setup_standard_hours: mkPrepMetric(), processing_standard_hours: mkPrepMetric(), required_standard_hours: mkPrepMetric(),
        }]));
        const emptyChgSide = { count: 0, known_count: 0, unknown_count: 0, changed_machine_count: 0, conflict: false, conflict_count: 0, events: [], issues: [] };
        const activePrepTask = mkTask(h.reference(1985), h.reference(1986), 10, [], { batch_id: 'B-ACT', process_label: '车削', sequence: 10 });
        const frozenPrepTask = mkTask(h.reference(1987), h.reference(1988), 20, [], {
          batch_id: 'B-FRZ', process_label: '铣削', sequence: 20,
          operation_effort: { before: effortSide, after: effortSide, counted_in_after: false, frozen_reason: { code: 'batch_withdrawn', message: frozenMsg } },
        });
        const unplannedRow = {
          operation_ref: h.reference(1989), batch_ref: b1, batch_id: 'B-UNP', process_label: '磨削', sequence: 30, piece_id: 'B',
          reason: { code: 'deferred', message: '缺料未安排' },
          operation_effort: { before: effortSide, after: effortSide, counted_in_after: true, frozen_reason: null },
        };
        const closedOutEffortSide = {
          ...effortSide,
          remaining_quantity: 0, setup_standard_hours: 0, processing_standard_hours: 0, required_standard_hours: 0,
          setup_state: 'already_completed', requirement_role: 'completed', allocation_state: 'completed',
          standard: { ...effortSide.standard, remaining_quantity: 0, standard_total_hours: 0 },
        };
        const closedOutRow = {
          operation_ref: h.reference(1990), batch_ref: b1, batch_id: 'B-CLS', process_label: '热处理', sequence: 40, piece_id: null,
          operation_effort: { before: closedOutEffortSide, after: closedOutEffortSide, counted_in_after: true, frozen_reason: null },
        };
        const r8a3Data = {
          ...wsDraft,
          tasks: [activePrepTask, frozenPrepTask],
          unplanned_operations: [unplannedRow],
          comparison: {
            ...wsDraft.comparison,
            preparation_common: { before: prepSide, after: prepSide, deltas: prepDeltas, role_totals: { before: prepRoleSide, after: prepRoleSide }, closed_out_operations: [closedOutRow] },
            changeover_common: { before: emptyChgSide, after: emptyChgSide },
          },
        };
        const picked = [];
        const prepMount = h.mount(TrialResults.Preparation, { data: r8a3Data, onSelect: ref => picked.push(ref) });
        try {
          const prepTable = h.walk(prepMount.tree).find(n => n.type === 'table' && n.props['aria-label'] === '工序准备需求');
          const bodyRows = h.walk(prepTable).filter(n => n.type === 'tr').slice(1);
          assert.strictEqual(bodyRows.length, 4, 'R8-A3: 准备表必须展示全部 4 行（tasks + unplanned + closed_out）');
          assert(visible(bodyRows[0]).includes('B-ACT · 车削 10') && h.walk(bodyRows[0]).some(n => n.type === 'button'), 'R8-A3: 正常有槽任务渲染跳转按钮');
          assert(visible(bodyRows[1]).includes('B-FRZ · 铣削 20') && visible(bodyRows[1]).includes(frozenMsg), 'R8-A3: 建稿冻结任务在安排状态列标示冻结原因');
          assert(visible(bodyRows[2]).includes('B-UNP · 磨削 30（分件 B）') && !h.walk(bodyRows[2]).some(n => n.type === 'button'), 'R8-A3: 未安排无槽行渲染纯文本且带分件标识');
          assert(visible(bodyRows[3]).includes('B-CLS · 热处理 40') && !visible(bodyRows[3]).includes('分件') && !h.walk(bodyRows[3]).some(n => n.type === 'button'), 'R8-A3: 建稿结案无槽行渲染纯文本且无分件时不加分件括号');
          click(h.walk(bodyRows[0]).find(n => n.type === 'button'));
          assert.deepStrictEqual(picked, [activePrepTask.task_ref]);
        } finally {
          prepMount.unmount();
        }
        const csvLines = TrialExport.preparation(r8a3Data).text.replace(/^\uFEFF/, '').trim().split('\r\n')
          .map(line => line.split(',').map(cell => cell.replace(/^"|"$/g, '')));
        assert.strictEqual(csvLines[0].length, 36, 'R8-A3: 准备导出 CSV 含 36 列');
        assert.strictEqual(csvLines[0][35], '当前汇总口径', 'R8-A3: 第 36 列为「当前汇总口径」');
        assert.strictEqual(csvLines.length, 1 + 4 * 2, 'R8-A3: 准备导出 CSV 覆盖 4 工序 × 原安排/当前试调 共 8 行');
        assert.strictEqual(csvLines[1][35], '计入原安排汇总');
        assert.strictEqual(csvLines[2][35], '计入当前汇总');
        assert.strictEqual(csvLines[3][35], '计入原安排汇总');
        assert.strictEqual(csvLines[4][35], frozenMsg, 'R8-A3: 冻结行当前侧口径写明冻结原因');
        assert.strictEqual(csvLines[5][27], '', 'R8-A3: unplanned 无槽行任务编号输出空串');
        assert.strictEqual(csvLines[7][27], '', 'R8-A3: closed_out 无槽行任务编号输出空串');
        assert.strictEqual(csvLines[8][35], '计入当前汇总');
      }

      // 30) R8-A6 & R8-A7：历史条目 uid 隔离 + 父子普通写错同步清除（不粘死 previous.error，且自动首屏 GET 不误清 restartWarning）。
      {
        const TrialAdoptionHistoryState = h.module('TrialAdoptionHistoryState.js').TrialAdoptionHistoryState;
        const syncScenRef = h.reference(1992);
        const syncScenario = mkSavedScenario({ scenario_ref: syncScenRef, name: 'R8-A6/A7 隔离与写错同步方案' });
        const prevReplace = w.history.replaceState, prevHistState = w.history.state;
        let failReplace = false;
        let resolveFirstGet = null;
        h.serve({
          'GET /api/workbench/v1/trial/scenarios/*/adoption-history': () => new Promise(resolve => {
            const payload = h.route.envelope({
              source: {
                scenario_ref: syncScenRef, draft_ref: d1, base: { plan_ref: p1 },
                base_identity: { kind: 'official', plan_ref: p1, version: 1, display_name: '正式采用方案' },
                baseline: { plan_ref: p1, version: 1 }, saved_by: '王工', saved_at: '2026-10-10T09:00:00', save_request_key: 'k'.repeat(32),
              },
              total_adoptions: 0, items: [], page: { number: 1, size: 20, total: 0, pages: 1 },
            }, { snapshot_ref: 'B'.repeat(32), as_of: '2026-10-10T09:00:00' });
            if (!resolveFirstGet) resolveFirstGet = () => resolve(payload);
            else resolve(payload);
          }),
        });
        w.history.replaceState = next => {
          if (failReplace) { const err = new Error('The operation is insecure.'); err.name = 'SecurityError'; throw err; }
          w.history.state = next;
        };
        // 同一份文档里先后打开的两个条目：WorkbenchNavigation.navigate 写入的 uid 与本文档的 boot_id 成对。
        const [entryE1, entryE2] = sourceData.sameDocumentTrialEntries;
        assert.deepStrictEqual([entryE1.key, entryE2.key, entryE1.uid + 1 === entryE2.uid, entryE1.boot_id === entryE2.boot_id], [1, 2, true, true]);
        w.history.state = { workbench: entryE2 };
        const syncMark = w.localStorage.writes.length;
        const syncMount = h.mount(TrialResults.Results, { data: syncScenario, adoptions: 0, onSelect() {} });
        const findTab = label => h.walk(syncMount.tree).find(n => n.type === 'button' && n.props.role === 'tab' && visible(n).startsWith(label));
        try {
          await syncMount.settle();
          // 在 E2 上切到采用记录时 replaceState 失败 -> 父级展示写错条；随后 replaceState 恢复、子组件首屏 GET 落地并 remember 成功 -> 父级旧写错红字同步清除！
          failReplace = true;
          click(findTab('采用记录'));
          await syncMount.settle();
          assert(visible(syncMount.tree).includes('本页试调页签记录保存失败，返回后可能无法恢复。'), 'R8-A7: 父级切页签写失败显示保存失败红字');
          // 此时模拟浏览器 Back 到 E1：E1 完全不受 E2 写失败内存态或红字污染
          w.history.state = { workbench: entryE1 };
          assert.strictEqual(TrialAdoptionHistoryState.readTabEntry(syncScenRef), null, 'R8-A6: E2 写失败内存态绝不串台到 E1');
          assert.strictEqual(TrialAdoptionHistoryState.readWriteError(syncScenRef), null, 'R8-A6: E2 写错绝不串台到 E1');
          // 回到 E2 并恢复 replaceState，放行子组件首屏 GET -> 子组件 remember 成功同步清掉父级保存失败红字
          w.history.state = { workbench: entryE2 };
          failReplace = false;
          resolveFirstGet();
          await syncMount.settle();
          assert(!visible(syncMount.tree).includes('本页试调页签记录保存失败'), 'R8-A7: 子组件后续 remember 成功同步清除父级旧写错红字');
          assert.strictEqual(TrialAdoptionHistoryState.readWriteError(syncScenRef), null);
          // 反向：子组件改筛选写失败 -> 子父均见写错；恢复后父级切页签 remember 成功 -> 写错同步清零
          failReplace = true;
          h.walk(syncMount.tree).find(n => n.type === 'select' && n.props['aria-label'] === '采用状态')
            .props.onChange({ target: { value: 'historical' } });
          await syncMount.settle();
          assert(visible(syncMount.tree).includes('采用记录已读取，但查看状态保存失败；返回后筛选可能无法恢复。'), 'R8-A7: 子组件筛选与重读持续写失败提示可见');
          assert(TrialAdoptionHistoryState.readWriteError(syncScenRef), 'R8-A7: 本条目写错已记录');
          failReplace = false;
          click(findTab('批次对比'));
          await syncMount.settle();
          assert(!visible(syncMount.tree).includes('采用记录已读取，但查看状态保存失败'), 'R8-A7: 父级切页签 remember 成功同步清除写错');
          assert.strictEqual(TrialAdoptionHistoryState.readWriteError(syncScenRef), null);
        } finally {
          failReplace = false;
          w.history.replaceState = prevReplace;
          syncMount.unmount();
          TrialAdoptionHistoryState.clear(syncScenRef);
          w.history.state = prevHistState;
          keysWrittenSince(syncMark).forEach(key => w.localStorage.removeItem(key));
        }
      }

      // 31) R9-A4：已退出/身份失效任务（operation_effort.frozen_reason 非空）统一收口：
      //     TrialDetails 顶部显著展示 frozen_reason.message、隐藏当前有效实绩锚提示、时间表头与编号依据回归预计时间、
      //     当前试调需求旁标明冻结不计当前汇总、第二份执行依据标题直接按 frozen_reason 标为「建草稿时的报工记录」；
      //     TrialResults 全部安排表头回到预计开/完工；TrialGantt 零跨度标记准确提示冻结原因而非按实绩固定。
      {
        const TrialContractMod = h.module('TrialContract.js').TrialContract;
        const frozenMsg = '所在批次已撤出，当前侧显示建草稿时冻结记录，不计入当前汇总。';
        const frozenAnchorTask = mkTask(h.reference(2001), h.reference(2002), 10, [], {
          batch_id: 'B-R9A4', process_label: '车削', changed: false, change_kind: 'unchanged',
          start: '2026-10-10T10:00:00', end: '2026-10-10T10:00:00',
          original: { machine_ref: m1, operator_ref: o1, start: '2026-10-10T08:00:00', end: '2026-10-10T10:00:00' },
          locked: true,
          edit_context: { can_change: false, blocked_reasons: [] },
          execution_anchor: { basis: 'completed_actuals', message: '报工零时长完工结案，按实际固定。' },
          operation_effort: { before: effortSide, after: effortSide, counted_in_after: false, frozen_reason: { code: 'batch_withdrawn', message: frozenMsg } },
        });
        assert.strictEqual(TrialContractMod.frozenReason(frozenAnchorTask).code, 'batch_withdrawn');
        assert.strictEqual(TrialContractMod.hasValidExecutionAnchor(frozenAnchorTask), false, 'R9-A4: 有 frozen_reason 时不再视为有效当前实绩锚');
        const frozenDraft = { ...wsDraft, draft_ref: h.reference(2003), tasks: [frozenAnchorTask], task_count: 1 };
        const detailMount = h.mount(TrialDetailsWithSession, {
          data: frozenDraft, selected: frozenAnchorTask.task_ref, commands: { busy: false, blocked: false, unconfirmed: false, clearRejection() {} },
          basis: { usable: () => true }, onSelect() {}, onRecheck() {}, guardOwner: 'r9a4-detail',
          inspectFocus: { current: null }, onCollapse() {},
        });
        try {
          const allText = n => n == null || typeof n === 'boolean' ? '' : Array.isArray(n) ? n.map(allText).join('') : typeof n !== 'object' ? String(n) : allText(n.children);
          const detailText = visible(detailMount.tree);
          const fullDetailText = allText(detailMount.tree);
          assert(detailText.includes(frozenMsg), 'R9-A4: 详情顶部显著展示冻结原因');
          assert(!fullDetailText.includes(frozenAnchorTask.execution_anchor.message), 'R9-A4: 冻结任务不渲染当前有效实绩锚提示');
          assert(detailText.includes('预计开工') && detailText.includes('预计完工'), detailText);
          assert(fullDetailText.includes('当前预计开工') && fullDetailText.includes('当前预计完工'), fullDetailText);
          assert(!fullDetailText.includes('实际开工') && !fullDetailText.includes('实际完工'), 'R9-A4: 冻结任务时间表头与编号依据不写实际开/完工');
          const effortSec = h.walk(detailMount.tree).find(n => n.type === 'details' && visible(n).includes('准备与加工需求'));
          assert(allText(effortSec).includes('当前试调需求（冻结，不计当前汇总）') && allText(effortSec).includes(frozenMsg), 'R9-A4: 冻结任务当前侧工时需求旁标明冻结不计当前汇总');
          const execSec = h.walk(detailMount.tree).find(n => n.type === 'details' && visible(n).includes('执行依据'));
          assert.deepStrictEqual(h.walk(execSec).filter(n => n.type === 'h4').map(visible), ['建草稿时的报工记录', '建草稿时的报工记录'], 'R9-A4: 冻结任务第二份执行依据标题直接走 frozen_reason 标为建草稿时的报工记录');
        } finally {
          detailMount.unmount();
        }
        const ganttMount = h.mount(TrialGantt, { data: frozenDraft, selected: null, onInspect() {}, detailsOpen: false, onToggleDetails() {} });
        try {
          const marker = h.walk(ganttMount.tree).find(n => n.props && n.props['data-task-ref'] === frozenAnchorTask.task_ref && n.props['data-actual-zero-anchor'] === 'true');
          assert(marker, 'R9-A4: 零跨度冻结锚在甘特中保持可见标记');
          assert(marker.props.title.includes('原试调安排 · ' + frozenMsg) && !marker.props.title.includes('按实绩固定'), marker.props.title);
        } finally {
          ganttMount.unmount();
        }
        const r9a4Mark = w.localStorage.writes.length;
        const resMount = h.mount(TrialResults.Results, { data: frozenDraft, adoptions: 0, onSelect() {} });
        try {
          await resMount.settle();
          click(h.walk(resMount.tree).find(n => n.type === 'button' && n.props.role === 'tab' && visible(n).startsWith('全部安排')));
          await resMount.settle();
          const tasksTable = h.walk(resMount.tree).find(n => n.type === 'table' && n.props['aria-label'] === '全部工序安排');
          const headerText = visible(h.walk(tasksTable).find(n => n.type === 'thead'));
          assert(headerText.includes('预计开工') && headerText.includes('预计完工') && !headerText.includes('开工时间') && !headerText.includes('完工时间'), headerText);
        } finally {
          resMount.unmount();
          keysWrittenSince(r9a4Mark).forEach(key => w.localStorage.removeItem(key));
        }
      }

      // 32) R9-A5：TrialControls.Table 显式 rowKey 消除同分件多冲突 React key 碰撞残留（同 operation_ref 下 2 -> 4 -> 2 无残留行）。
      {
        const TrialControlsMod = h.module('TrialControls.jsx').TrialControls;
        const TrialContractMod = h.module('TrialContract.js').TrialContract;
        const sharedOpRef = h.reference(2010), tShared = h.reference(2011), tRel1 = h.reference(2012), tRel2 = h.reference(2013);
        const issueA = { code: 'machine_overlap', severity: 'blocker', task_ref: tShared, operation_ref: sharedOpRef, related_task_ref: tRel1, message: '冲突甲：同设备重叠' };
        const issueB = { code: 'operator_overlap', severity: 'blocker', task_ref: tShared, operation_ref: sharedOpRef, related_task_ref: tRel1, message: '冲突乙：同人员重叠' };
        const issueC = { code: 'machine_overlap', severity: 'blocker', task_ref: tShared, operation_ref: sharedOpRef, related_task_ref: tRel2, message: '冲突丙：第二台设备重叠' };
        const issueD = { code: 'hold_window_override', severity: 'warning', task_ref: tShared, operation_ref: sharedOpRef, message: '提示丁：调动不重排时段' };
        const tasks = [mkTask(tShared, sharedOpRef, 10, []), mkTask(tRel1, h.reference(2014), 20, []), mkTask(tRel2, h.reference(2015), 30, [])];
        const subjects = TrialContractMod.taskIndexes(tasks);
        let setRows = null;
        function IssuesHarness() {
          const [rows, updateRows] = w.React.useState([issueA, issueB]);
          setRows = updateRows;
          return w.React.createElement(TrialControlsMod.Issues, { rows, subjects, layout: 'table', onLocate() {} });
        }
        const issuesMount = h.mount(IssuesHarness, {});
        const bodyRowsOf = tree => {
          const tbl = h.walk(tree).find(n => n.type === 'table' && n.props['aria-label'] === '约束问题');
          return h.walk(tbl).filter(n => n.type === 'tr').slice(1);
        };
        const collectRawTrKeys = (rows) => {
          const tableEl = TrialControlsMod.Issues({ rows, subjects, layout: 'table', onLocate() {} });
          // Direct invocation of Table's rowKey via its rendered tbody children:
          const rowKey = tableEl.props.rowKey;
          return tableEl.props.rows.map((r, i) => rowKey(r, i));
        };
        const assertUniqueKeys = (rows, label) => {
          const keys = collectRawTrKeys(rows);
          assert.strictEqual(new Set(keys).size, keys.length, label + ': rowKey 必须互不碰撞: ' + JSON.stringify(keys));
          assert(keys.every(k => k && k !== sharedOpRef), label + ': rowKey 不得退化为共享 operation_ref');
          return keys;
        };
        try {
          await issuesMount.settle();
          assert.strictEqual(bodyRowsOf(issuesMount.tree).length, 2, 'R9-A5: 初始 2 条同工序冲突');
          assert.deepEqual(h.walk(issuesMount.tree).filter(n => n.type === 'button').map(n => [n.props['aria-label'].split(' ')[0], n.props['data-wb-print-value']]),
            [['定位问题工序', true], ['定位关联工序', true], ['定位问题工序', true], ['定位关联工序', true]], '约束问题表的问题工序与关联工序按钮写的是工序名，打印时随表保留');
          const keys2 = assertUniqueKeys([issueA, issueB], 'R9-A5 初始 2 条');
          setRows([issueA, issueB, issueC, issueD]);
          await issuesMount.settle();
          assert.strictEqual(bodyRowsOf(issuesMount.tree).length, 4, 'R9-A5: 扩增至 4 条同工序冲突');
          const keys4 = assertUniqueKeys([issueA, issueB, issueC, issueD], 'R9-A5 扩增 4 条');
          assert.strictEqual(keys4[0], keys2[0], 'R9-A5: 既有冲突扩增时保持稳定身份键');
          setRows([issueA, issueD]);
          await issuesMount.settle();
          const finalRows = bodyRowsOf(issuesMount.tree);
          assert.strictEqual(finalRows.length, 2, 'R9-A5: 2 -> 4 -> 2 冲突解除后无 React key 碰撞残留行');
          const keysBack = assertUniqueKeys([issueA, issueD], 'R9-A5 收回 2 条');
          assert.strictEqual(keysBack[0], keys4[0]);
          assert.strictEqual(keysBack[1], keys4[3]);
          const finalText = visible(issuesMount.tree);
          assert(finalText.includes('冲突甲：同设备重叠') && finalText.includes('提示丁：调动不重排时段'), finalText);
          assert(!finalText.includes('冲突乙：同人员重叠') && !finalText.includes('冲突丙：第二台设备重叠'), finalText);
        } finally {
          issuesMount.unmount();
        }
      }

      // 33) R9-A6 & R9-A7：F5 跨实例 boot_id 不撞号 + 直达首屏首次滚动 key=0 键稳定不丢内存态 + 连续两次 replaceState 失败双提示并存。
      {
        const TrialAdoptionHistoryState = h.module('TrialAdoptionHistoryState.js').TrialAdoptionHistoryState;
        const r9ScenRef = h.reference(2020);
        const r9Scenario = mkSavedScenario({ scenario_ref: r9ScenRef, name: 'R9-A6/A7 跨刷新与双提示方案' });
        const prevReplace = w.history.replaceState, prevHistState = w.history.state;
        let failReplace = false;
        w.history.replaceState = next => {
          if (failReplace) { const err = new Error('The operation is insecure.'); err.name = 'SecurityError'; throw err; }
          w.history.state = next;
        };
        try {
          // (a) F5 跨实例 boot_id 不撞号：刷新前后两份文档各自重新加载导航模块、真实打开同一方案，同深度同 uid=1 但 boot_id 不同，绝不串台
          const [preReloadEntry, postReloadEntry] = sourceData.reloadedTrialEntries;
          assert.deepStrictEqual([preReloadEntry.uid, postReloadEntry.uid, preReloadEntry.key, postReloadEntry.key], [1, 1, 1, 1], 'R9-A6: 两份文档的首个导航条目同深度、uid 都从 1 起');
          assert.deepStrictEqual([preReloadEntry.context.scenario_ref, postReloadEntry.context.scenario_ref], [r9ScenRef, r9ScenRef]);
          assert.notStrictEqual(preReloadEntry.boot_id, postReloadEntry.boot_id, 'R9-A6: 两份文档各自生成 boot_id');
          w.history.state = { workbench: preReloadEntry };
          failReplace = true;
          TrialAdoptionHistoryState.remember(r9ScenRef, { tab: 'adoptions', status: 'historical', page: 2, size: 10 });
          assert.strictEqual(TrialAdoptionHistoryState.restore(r9ScenRef).status, 'historical');
          assert(TrialAdoptionHistoryState.readWriteError(r9ScenRef), 'R9-A6: 刷新前条目写失败记入自身 boot_id 槽位');
          w.history.state = { workbench: postReloadEntry };
          assert.strictEqual(TrialAdoptionHistoryState.readTabEntry(r9ScenRef), null, 'R9-A6: F5 后新实例同 uid=1 不串入旧实例内存态');
          assert.strictEqual(TrialAdoptionHistoryState.readWriteError(r9ScenRef), null, 'R9-A6: F5 后新实例同 uid=1 不串入旧实例写错');
          w.history.state = { workbench: preReloadEntry };
          failReplace = false;
          TrialAdoptionHistoryState.clear(r9ScenRef);

          // (b) 直达首屏尚无 workbench 写失败 -> 首次原页滚动 remember 写入 key=0（无 uid）后键仍稳为 root|scenarioRef，不丢内存态且不改写 wbEntry
          w.history.state = null;
          failReplace = true;
          TrialAdoptionHistoryState.remember(r9ScenRef, { tab: 'adoptions', status: 'current', page: 3, size: 10 });
          const rootWb = Object.freeze({ view: 'trial', context: { scenario_ref: r9ScenRef }, key: 0, scroll: { windowTop: 120, windowLeft: 0, mainTop: 0, mainLeft: 0, containers: {} } });
          w.history.state = { workbench: rootWb };
          assert.strictEqual(TrialAdoptionHistoryState.restore(r9ScenRef).status, 'current', 'R9-A6: 直达页首次滚动写 key=0 后内存筛选不丢失');
          assert.strictEqual(TrialAdoptionHistoryState.restore(r9ScenRef).page, 3);
          assert(TrialAdoptionHistoryState.readWriteError(r9ScenRef), 'R9-A6: 直达页首次滚动写 key=0 后写错不丢失');
          failReplace = false;
          TrialAdoptionHistoryState.clear(r9ScenRef);

          // (c) R9-A7 双提示独立展示：restart 失败 + 重挂后首屏 GET remember 失败 -> 两条提示同时可见；用户主动筛选后清除 restartWarning
          w.history.state = { workbench: postReloadEntry, trialAdoptionHistory: { scenario_ref: r9ScenRef, tab: 'adoptions', status: 'current', page: 2, size: 10, snapshot_ref: 'A'.repeat(32) } };
          h.serve({
            'GET /api/workbench/v1/trial/scenarios/*/adoption-history': () => h.route.envelope({
              source: {
                scenario_ref: r9ScenRef, draft_ref: d1, base: { plan_ref: p1 },
                base_identity: { kind: 'official', plan_ref: p1, version: 1, display_name: '正式采用方案' },
                baseline: { plan_ref: p1, version: 1 }, saved_by: '王工', saved_at: '2026-10-10T09:00:00', save_request_key: 'k'.repeat(32),
              },
              total_adoptions: 0, items: [], page: { number: 1, size: 10, total: 0, pages: 1 },
            }, { snapshot_ref: 'C'.repeat(32), as_of: '2026-10-10T09:00:00' }),
          });
          failReplace = true;
          TrialAdoptionHistoryState.restart(r9ScenRef);
          const TrialAdoptionHistory = h.module('TrialAdoptionHistory.jsx').TrialAdoptionHistory;
          const twinMount = h.mount(TrialAdoptionHistory, { data: r9Scenario, adoptions: 1 });
          try {
            await twinMount.settle();
            const twinText = visible(twinMount.tree);
            assert(twinText.includes('正式采用已生效，但本页查看状态保存失败；返回后筛选可能无法恢复。'), 'R9-A7: restartWarning 保持独立可见: ' + twinText);
            assert(twinText.includes('采用记录已读取，但查看状态保存失败；返回后筛选可能无法恢复。'), 'R9-A7: 首屏 GET 写错同时独立可见，不被 restartWarning 互相遮盖: ' + twinText);
            // 用户主动改筛选后清除 restartWarning
            failReplace = false;
            h.walk(twinMount.tree).find(n => n.type === 'select' && n.props['aria-label'] === '采用状态')
              .props.onChange({ target: { value: 'all' } });
            await twinMount.settle();
            assert(!visible(twinMount.tree).includes('正式采用已生效，但本页查看状态保存失败'), 'R9-A7: 用户主动改筛选后清除已展示的 restartWarning');
          } finally {
            twinMount.unmount();
          }
        } finally {
          failReplace = false;
          w.history.replaceState = prevReplace;
          TrialAdoptionHistoryState.clear(r9ScenRef);
          w.history.state = prevHistState;
        }
      }

      // 34) R9-A8：首次采用提交 POST 悬停在途显示「正在提交保存并采用请求。」/「正在提交正式采用请求。」（不误显已通过预检或正在核对条件）。
      {
        const r9a8DraftRef = h.reference(2030), r9a8ScenRef = h.reference(2031);
        const r9a8Draft = { ...wsDraft, draft_ref: r9a8DraftRef, revision: 1 };
        const r9a8Scenario = mkSavedScenario({ scenario_ref: r9a8ScenRef, name: 'R9-A8 首次提交在途方案' });
        const handlerKey = 'aps_workbench_handler_v1';
        const prevHandler = w.localStorage.getItem(handlerKey);
        w.localStorage.setItem(handlerKey, '赵工');
        let releaseSaveAdopt = null, releaseAdopt = null;
        h.serve({
          'POST /api/workbench/v1/trial/drafts/*/save-and-adopt-preview': () => h.route.envelope({
            draft_ref: r9a8DraftRef, expected_revision: 1, task_count: 2,
            baseline: { plan_ref: p1, version: 1 },
            impact_summary: { red: 0, orange: 0, yellow: 0, green: 0, neutral: 0 },
            validation: { can_adopt: true, issues: [] },
            write_context: { write_token: 'V'.repeat(32), expires_at: new Date(Date.now() + 15 * 60 * 1000).toISOString() },
          }, { as_of: '2026-10-10T09:00:00' }),
          'POST /api/workbench/v1/trial/drafts/*/save-and-adopt': call => new Promise(resolve => {
            releaseSaveAdopt = () => resolve({
              ok: true, schema_version: 1, result: 'committed', receipt_ref: 'f'.repeat(32), replayed: false, warnings: [],
              data: { scenario_ref: h.reference(2032), scenario_name: call.body.input.name, row_count: 2, official_plan: { plan_ref: h.reference(2033), version: 2 } },
            });
          }),
          'POST /api/workbench/v1/trial/scenarios/*/adopt-preview': () => h.route.envelope({
            scenario_ref: r9a8ScenRef, draft_ref: d1, task_count: 2, scenario_task_count: 2,
            baseline: { plan_ref: p1, version: 1 },
            impact_summary: { red: 0, orange: 0, yellow: 0, green: 0, neutral: 0 },
            validation: { can_adopt: true, issues: [] },
            write_context: { write_token: 'W'.repeat(32), expires_at: new Date(Date.now() + 15 * 60 * 1000).toISOString() },
          }, { as_of: '2026-10-10T09:00:00' }),
          'POST /api/workbench/v1/trial/scenarios/*/adopt': () => new Promise(resolve => {
            releaseAdopt = () => resolve({
              ok: true, schema_version: 1, result: 'committed', receipt_ref: '1'.repeat(32), replayed: false, warnings: [],
              data: { row_count: 2, official_plan: { plan_ref: h.reference(2034), version: 2 } },
            });
          }),
        });
        const saveAdoptMount = h.mount(TrialAdoptionAction, {
          data: r9a8Draft, disabled: false, beforeOpen: async () => true,
          onReloadDraft: async () => r9a8Draft, onOpenScenario() {}, onAdopted() {}, onNavigate() {},
        });
        try {
          await saveAdoptMount.settle();
          click(button(saveAdoptMount.tree, '保存并正式采用'));
          await saveAdoptMount.settle();
          h.walk(saveAdoptMount.tree).find(n => n.type === 'input' && n.props['aria-label'] === '试调方案名称')
            .props.onChange({ target: { value: '在途验证方案' } });
          await saveAdoptMount.settle();
          click(button(saveAdoptMount.tree, '确认保存并采用'));
          await saveAdoptMount.settle();
          const inFlightText = visible(saveAdoptMount.tree);
          assert(inFlightText.includes('正在提交保存并采用请求。'), 'R9-A8: 一步采用首次提交在途显示正在提交保存并采用请求: ' + inFlightText);
          assert(!inFlightText.includes('本次采用预检已通过') && !inFlightText.includes('可以直接改'), inFlightText);
          releaseSaveAdopt();
          await saveAdoptMount.settle();
          assert(visible(saveAdoptMount.tree).includes('已保存方案《在途验证方案》并正式采用'));
        } finally {
          saveAdoptMount.unmount();
        }
        const adoptMount = h.mount(TrialAdoptionAction, {
          data: r9a8Scenario, disabled: false, onAdopted() {}, onNavigate() {},
        });
        try {
          await adoptMount.settle();
          click(button(adoptMount.tree, '采用方案'));
          await adoptMount.settle();
          click(button(adoptMount.tree, '确认正式采用'));
          await adoptMount.settle();
          const inFlightAdoptText = visible(adoptMount.tree);
          assert(inFlightAdoptText.includes('正在提交正式采用请求。'), 'R9-A8: 已保存方案首次采用在途显示正在提交正式采用请求: ' + inFlightAdoptText);
          assert(!inFlightAdoptText.includes('本次采用预检已通过') && !inFlightAdoptText.includes('可以直接改'), inFlightAdoptText);
          releaseAdopt();
          await adoptMount.settle();
          assert(visible(adoptMount.tree).includes('已确认：这次生成正式计划第 2 版'));
        } finally {
          adoptMount.unmount();
          if (prevHandler === null) w.localStorage.removeItem(handlerKey);
          else w.localStorage.setItem(handlerKey, prevHandler);
        }
      }

      // 35) R9-A10：设备改名后原安排侧换型冲突与换型事件设备名均读取本侧 machine_label，100% 同源一致（不被当前资源目录新名覆盖）。
      {
        const oldMachineLabel = 'M1 · 建稿旧名车床';
        const renamedResources = {
          ...resources,
          machines: [{ ref: m1, business_code: 'M1', label: '改名后新车床', status: 'active' }, ...resources.machines.slice(1)],
        };
        const mkPrepMetric = () => ({ value: 1, known_subtotal: 1, state: 'complete', known_count: 1, unknown_count: 0, total_count: 1, reason: null });
        const prepMetricKeys = ['pending_setup_hours', 'scheduled_setup_hours', 'unplanned_setup_hours', 'deferred_setup_hours',
          'pending_processing_hours', 'scheduled_processing_hours', 'unplanned_processing_hours', 'deferred_processing_hours'];
        const prepSide = Object.fromEntries(prepMetricKeys.map(k => [k, mkPrepMetric()]));
        const prepDeltas = Object.fromEntries(prepMetricKeys.map(k => [k, { value: 0, reason: null }]));
        const prepRoleSide = Object.fromEntries(['retained', 'execution', 'completed'].map(role => [role, {
          count: 0, setup_standard_hours: mkPrepMetric(), processing_standard_hours: mkPrepMetric(), required_standard_hours: mkPrepMetric(),
        }]));
        const t1 = mkTask(h.reference(2040), h.reference(2041), 10, [], { batch_id: 'B-A10', process_label: '车削' });
        const t2 = mkTask(h.reference(2042), h.reference(2043), 20, [], { batch_id: 'B-A10', process_label: '铣削' });
        const beforeSide = {
          count: null, known_count: 1, unknown_count: 1, changed_machine_count: null, conflict: true, conflict_count: 1,
          events: [{
            machine_ref: m1, machine_label: oldMachineLabel, sequence: 1,
            previous_operation_ref: t1.operation_ref, next_operation_ref: t2.operation_ref, previous_row_ref: t1.original.row_ref, next_row_ref: t2.original.row_ref,
            previous_type: '车削', next_type: '铣削',
            previous_end: '2026-10-10T10:00:00', next_start: '2026-10-10T09:30:00', overlap: true,
          }],
          issues: [{
            code: 'arrangement_conflict', message: '设备上的不同工序安排重叠，工种切换统计附冲突状态。',
            machine_ref: m1, machine_label: oldMachineLabel,
            previous_operation_ref: t1.operation_ref, next_operation_ref: t2.operation_ref,
            previous_row_ref: t1.original.row_ref, next_row_ref: t2.original.row_ref,
            previous_start: '2026-10-10T08:00:00', previous_end: '2026-10-10T10:00:00', next_start: '2026-10-10T09:30:00', next_end: '2026-10-10T11:00:00',
          }],
        };
        const emptySide = { count: 0, known_count: 0, unknown_count: 0, changed_machine_count: 0, conflict: false, conflict_count: 0, events: [], issues: [] };
        const a10Data = {
          ...wsDraft,
          tasks: [t1, t2],
          unplanned_operations: [],
          resources: renamedResources,
          comparison: {
            ...wsDraft.comparison,
            preparation_common: { before: prepSide, after: prepSide, deltas: prepDeltas, role_totals: { before: prepRoleSide, after: prepRoleSide }, closed_out_operations: [] },
            changeover_common: { before: beforeSide, after: emptySide },
          },
        };
        const a10Mount = h.mount(TrialResults.Preparation, { data: a10Data, onSelect() {} });
        try {
          const beforeSection = h.walk(a10Mount.tree).find(n => n.type === 'section' && visible(n).includes('原安排工种切换明细'));
          const conflictTable = h.walk(beforeSection).find(n => n.type === 'table' && n.props['aria-label'] === '约束问题');
          const eventTable = h.walk(beforeSection).find(n => n.type === 'table' && n.props['aria-label'] === '原安排工种切换');
          assert(visible(conflictTable).includes(oldMachineLabel) && !visible(conflictTable).includes('改名后新车床'), 'R9-A10: 原安排侧换型冲突设备名直接使用本侧 machine_label: ' + visible(conflictTable));
          assert(visible(eventTable).includes(oldMachineLabel) && !visible(eventTable).includes('改名后新车床'), 'R9-A10: 原安排侧换型事件设备名同源一致: ' + visible(eventTable));
        } finally {
          a10Mount.unmount();
        }
      }

      // 36) P6（原 R10-A7）：建稿预检与按现场刷新预检随带紧凑 issue_subjects（{by_task_ref, by_operation_ref}），
      //     layout="static" 卡片列表统一写出主对象（含未安排工序）与关联对象标签，弹窗零按钮；无对象时按批次或「整体」兜底。
      {
        const tMain = h.reference(2050), tOther = h.reference(2051), opUnplanned = h.reference(2052);
        const overlapIssues = [
          { code: 'machine_overlap', severity: 'blocker', task_ref: tMain, related_task_ref: tOther, message: '同一设备的安排时间重叠。' },
          { code: 'operator_overlap', severity: 'blocker', task_ref: tOther, related_task_ref: tMain, message: '同一人员的安排时间重叠。' },
          { code: 'precedence_violation', severity: 'blocker', operation_ref: opUnplanned, related_task_ref: tMain, batch_id: 'B-R10', message: '未安排工序已开工早于前序完工。' },
          { code: 'piece_scope_incomplete', severity: 'blocker', batch_id: 'B-R10', message: '试调要包含全部共同工序和分件工序，现在有缺漏。' },
          { code: 'execution_resource_unknown', severity: 'blocker', message: '现场数据里没有设备人员编号，范围外的占用情况无法判断。' },
        ];
        const overlapSubjects = {
          by_task_ref: {
            [tMain]: { batch_id: 'B-R10', sequence: 10, process_label: '车削', piece_id: null },
            [tOther]: { batch_id: 'B-R10', sequence: 20, process_label: '铣削', piece_id: 'A' },
          },
          by_operation_ref: {
            [opUnplanned]: { batch_id: 'B-R10', sequence: 30, process_label: '磨削', piece_id: 'P2' },
          },
        };
        h.serve({
          'POST /api/workbench/v1/trial/drafts/preview': () => h.route.envelope({
            base: { plan_ref: p1 }, base_identity: { kind: 'official', plan_ref: p1, version: 1, display_name: '正式采用方案' },
            task_count: 2, validation: { constraints_status: 'blocked', issues: overlapIssues }, issue_subjects: overlapSubjects,
            write_context: { write_token: 'C'.repeat(32), expires_at: null },
          }, { as_of: '2026-10-10T09:00:00' }),
          'POST /api/workbench/v1/trial/drafts/*/refresh-preview': () => h.route.envelope({
            draft_ref: d1, base: { plan_ref: p1 }, base_identity: { kind: 'official', plan_ref: p1, version: 2, display_name: '正式采用方案' },
            baseline: { plan_ref: p1, version: 2 }, scope: {}, task_count: 2, validation: { constraints_status: 'blocked', issues: overlapIssues },
            issue_subjects: overlapSubjects, derivation: { kind: 'refresh', from: d1, from_name: null, carried: 0, skipped: [] },
            write_context: { write_token: 'R'.repeat(32), expires_at: null },
          }, { as_of: '2026-10-10T09:00:00' }),
        });
        const previews = [
          ['建稿预检', TrialCatalog.Create, { initialBase: { plan_ref: p1 }, initialScope: {}, fixedBase: true, commands: refreshCmds, onClose() {} }],
          ['按现场刷新预检', TrialCatalog.Refresh, { data: wsDraft, commands: refreshCmds, onClose() {} }],
        ];
        for (const [label, Dialog, props] of previews) {
          const mount = h.mount(Dialog, props);
          try {
            await mount.settle();
            const list = h.walk(mount.tree).find(n => n.type === 'ul' && n.props['aria-label'] === '约束问题');
            assert(list, label + '：预检弹窗应以 layout="static" 卡片列表渲染约束问题');
            const items = h.walk(list).filter(n => n.type === 'li').map(li => visible(li));
            assert.strictEqual(items.length, 5);
            assert(items[0].includes('B-R10 · 10 车削') && items[0].includes('关联：B-R10 · 20 铣削（分件 A）') && items[0].includes('同一设备的安排时间重叠。'), items[0]);
            assert(items[1].includes('B-R10 · 20 铣削（分件 A）') && items[1].includes('关联：B-R10 · 10 车削') && items[1].includes('同一人员的安排时间重叠。'), items[1]);
            assert(items[2].includes('B-R10 · 30 磨削（分件 P2）') && items[2].includes('关联：B-R10 · 10 车削') && items[2].includes('未安排工序已开工早于前序完工。'), items[2]);
            assert(items[3].includes('批次 B-R10') && items[3].includes('试调要包含全部共同工序和分件工序，现在有缺漏。'), items[3]);
            assert(items[4].includes('整体') && items[4].includes('现场数据里没有设备人员编号，范围外的占用情况无法判断。'), items[4]);
            assert.strictEqual(h.walk(list).filter(n => n.type === 'button').length, 0, label + '：预检弹窗没有可定位的工序，问题区不出跳转按钮');
          } finally {
            mount.unmount();
          }
        }
      }

      // 37) R10-A8 + A4：问题行按业务身份取键：B2、B3 同时报同一句分件缺漏时按批次互不串键；
      //     B2 修好消失后，B3 这一行的 React key 与上一帧完全相同，不会被当成另一行重挂。
      {
        const TrialControlsMod = h.module('TrialControls.jsx').TrialControls;
        const pieceIssue = batch_id => ({ code: 'piece_scope_incomplete', severity: 'blocker', batch_id, message: '试调要包含全部共同工序和分件工序，现在有缺漏。请点「刷新当前试调」重新试调。' });
        // 问题表每一行的 React key：在一个挂载的组件里真实渲染 Issues / Overlaps 交出的 Table，读出表体每个 <tr> 元素的 key。
        const renderedRowKeys = (Component, props) => {
          let keys = null;
          function KeyProbe() {
            const table = Component(props);
            const found = [];
            const visit = node => {
              if (Array.isArray(node)) { node.forEach(visit); return; }
              if (!node || typeof node !== 'object' || !node.props) return;
              if (node.type === 'tr' && node.key !== null) found.push(node.key);
              visit(node.props.children);
            };
            visit(table.type(table.props));
            keys = found;
            return null;
          }
          h.mount(KeyProbe, {}).unmount();
          return keys;
        };
        const issueKeys = rows => renderedRowKeys(TrialControlsMod.Issues, { rows, subjects: { by_task_ref: {}, by_operation_ref: {} }, layout: 'table', onLocate() {} });
        const both = issueKeys([pieceIssue('B2'), pieceIssue('B3')]);
        assert.strictEqual(both.length, 2);
        assert.notStrictEqual(both[0], both[1], 'R10-A8: 同文案分件缺漏的两行按批次取得互异的键: ' + JSON.stringify(both));
        const onlyB3 = issueKeys([pieceIssue('B3')]);
        assert.deepStrictEqual(onlyB3, [both[1]], 'R10-A8: B2 消失后 B3 的 React key 与上一帧完全相等');
        // A4：同一道安排覆盖另一道工序上午、下午两段实绩，两条设备重叠各有键；作废上午那段、下午段改编为第 0 段后，下午这一行的键不变。
        const overlapIssue = (low, high, index) => ({ code: 'arrangement_conflict', message: '设备上的不同工序安排重叠，工种切换统计附冲突状态。',
          machine_ref: h.reference(2060), machine_label: '一号车床',
          previous_operation_ref: h.reference(2061), previous_row_ref: h.reference(2062), previous_segment_index: null, previous_display_segment_index: null,
          previous_start: '2026-10-10T08:30:00', previous_end: '2026-10-10T16:00:00',
          next_operation_ref: h.reference(2063), next_row_ref: h.reference(2064), next_segment_index: index, next_display_segment_index: null,
          next_start: '2026-10-10T' + low, next_end: '2026-10-10T' + high });
        const overlapKeys = rows => renderedRowKeys(TrialControlsMod.Overlaps, { rows, onSelect() {}, arrangements: new Map([2062, 2064].map(n => [h.reference(n), { task_ref: h.reference(n), operation_ref: h.reference(n - 1), batch_id: 'B', sequence: 1, process_label: 'x', piece_id: null }])) });
        const pair = overlapKeys([overlapIssue('09:00:00', '10:00:00', 0), overlapIssue('14:00:00', '15:00:00', 1)]);
        assert.strictEqual(new Set(pair).size, 2, 'A4: 同一工序对的两段重叠键互异: ' + JSON.stringify(pair));
        assert.deepStrictEqual(overlapKeys([overlapIssue('14:00:00', '15:00:00', 0)]), [pair[1]], 'A4: 删去上午那段后，下午这一行的键与上一帧相同');
      }

      // 33) B4 Bug 3 + Bug 4 前端契约：
      //     (a) TrialControls.Issues 单工序抽屉视角翻转对称冲突，绝不出现“关联：自己”，点击关联工序跳向另一端；
      //     (b) TrialWorkspace Finish 普通保存弹窗无问题且无未安排时不渲染虚假勾选框，有问题/未安排时按真实状态提示；
      //     (c) TrialAdoptionControls + TrialAdoptionAction + TrialWorkspace：
      //         - 采用成功窗「进入正式计划」走 onNavigate('analysis', { follow_latest: true })（外层带 return_to 时一并附带），直达最新正式计划；
      //         - 正式根草稿采用成功 / trial_baseline_changed 提供「按最新现场刷新」原地续办；
      //         - 候选根草稿采用成功 / trial_baseline_changed 提供「基于当前正式计划新建试调」原地续办，带显式 plan_ref 并清空旧 task_origin，且在途目录查询切弹窗时立即中止不覆盖保存窗。
      {
        const TrialControlsMod = h.module('TrialControls.jsx').TrialControls;
        const TrialContractMod = h.module('TrialContract.js').TrialContract;
        const TrialAdoptionAction = h.module('TrialAdoptionAction.jsx').TrialAdoptionAction;
        assert.strictEqual(TrialControlsMod.issueSubjects, undefined, 'B6: TrialControls 不再导出重复扫描的 issueSubjects');
        const taskA = { task_ref: h.reference(2101), row_ref: h.reference(2101), operation_ref: h.reference(2106), original: { row_ref: h.reference(2102) }, batch_id: 'B-SYM-A', sequence: 10, process_label: '粗车', piece_id: null };
        const taskB = { task_ref: h.reference(2103), row_ref: h.reference(2103), operation_ref: h.reference(2107), original: { row_ref: h.reference(2104) }, batch_id: 'B-SYM-B', sequence: 20, process_label: '精铣', piece_id: 'P1' };
        const symIssue = { code: 'machine_overlap', severity: 'blocker', task_ref: taskA.task_ref, related_task_ref: taskB.task_ref, message: '设备安排重叠。' };
        const jumped = [];
        const opUnplanned = h.reference(2105);
        const symSubjects = TrialContractMod.taskIndexes(
          [taskA, taskB],
          [{ operation_ref: opUnplanned, batch_id: 'B-SYM-U', sequence: 30, process_label: '热处理', piece_id: 'P2' }],
          [],
        );
        const drawerB = h.render(TrialControlsMod.Issues, { rows: [symIssue], subjects: symSubjects, layout: 'compact', currentTaskRef: taskB.task_ref, onLocate: ref => jumped.push(ref) });
        assert(!h.walk(drawerB).some(n => n.type === 'table'), 'P6: layout="compact" 使用通栏卡片列表，不渲染挤窄 65px 表格');
        const drawerBText = visible(drawerB);
        assert(drawerBText.includes('关联：B-SYM-A · 10 粗车'), 'B4 Bug 3: 选中 B 时对称冲突展示另一端 A: ' + drawerBText);
        assert(!drawerBText.includes('关联：B-SYM-B'), 'B4 Bug 3: 选中 B 时绝不出现“关联：自己”: ' + drawerBText);
        const jumpBtnB = h.walk(drawerB).find(n => n.type === 'button' && visible(n) === '关联：B-SYM-A · 10 粗车');
        assert(jumpBtnB && jumpBtnB.props['aria-label'] === '定位关联工序 B-SYM-A · 10 粗车', 'P6: 抽屉提供带完整工序名的关联定位按钮，无泛称「关联工序」');
        click(jumpBtnB);
        assert.deepStrictEqual(jumped, [taskA.task_ref], 'B4 Bug 3: 点击关联工序跳向另一端 A');
        // layout="table"：底部页签正文不拼接（关联：...），对象列带完整名称按钮且未安排工序仅显示身份文本
        const unarrangedIssue = { code: 'precedence_violation', severity: 'blocker', operation_ref: opUnplanned, related_task_ref: taskA.task_ref, batch_id: 'B-SYM-U', message: '未安排工序已开工。' };
        const tableView = h.render(TrialControlsMod.Issues, { rows: [symIssue, unarrangedIssue], subjects: symSubjects, layout: 'table', onLocate: ref => jumped.push(ref) });
        const tableRows = h.walk(h.walk(tableView).find(n => n.type === 'tbody')).filter(n => n.type === 'tr');
        assert.strictEqual(visible(tableRows[0].children[1]), '设备安排重叠。', 'P6: layout="table" 问题正文不拼接关联对象');
        const row0Buttons = h.walk(tableRows[0]).filter(n => n.type === 'button').map(n => visible(n));
        assert.deepStrictEqual(row0Buttons, ['B-SYM-A · 10 粗车', '关联：B-SYM-B · 20 精铣（分件 P1）'], 'P6: 主/关联按钮均带完整名称，无泛称「工序」「关联工序」');
        const row1Buttons = h.walk(tableRows[1]).filter(n => n.type === 'button').map(n => visible(n));
        assert.deepStrictEqual(row1Buttons, ['关联：B-SYM-A · 10 粗车'], 'P6: 未安排工序不生成假定位按钮，仅关联任务可定位');
        assert(visible(tableRows[1].children[2]).includes('B-SYM-U · 30 热处理（分件 P2）'), 'P6: 未安排工序显示完整身份文本');

        // (b) Finish 弹窗：干净草稿无虚假确认勾选框；仅未安排工序时只提示未安排工序
        const cleanDraft = {
          ...wsDraft,
          draft_ref: h.reference(2110),
          validation: { constraints_status: 'valid', issues: [] },
          unplanned_operations: [],
          write_context: { write_token: 'C'.repeat(32), expires_at: new Date(Date.now() + 600000).toISOString(), capabilities: { 'trial.save': true, 'trial.discard': true, 'trial.change': true }, blocked_reasons: [] },
        };
        const unplannedOnlyDraft = {
          ...cleanDraft,
          draft_ref: h.reference(2111),
          unplanned_operations: [{ operation_ref: h.reference(2112), batch_id: 'B-U1', sequence: 30, process_label: '检验', piece_id: null, reason: { code: 'base_operation_unscheduled', message: '未安排' } }],
        };
        let activeFinishDraft = cleanDraft;
        const cleanSaveBodies = [];
        h.setStub('TrialGantt.jsx', Object.assign(() => null, { resourceNames: () => r => r, drawableResourceLanes: () => ({ batch: new Set(), machine: new Set(), operator: new Set() }) }));
        h.serve({
          'GET /api/workbench/v1/trial/drafts/*': () => h.route.envelope(activeFinishDraft, { snapshot_ref: 'F'.repeat(32), as_of: '2026-10-10T09:00:00' }),
          'POST /api/workbench/v1/trial/drafts/*/save': call => {
            cleanSaveBodies.push(call.body.input);
            return { ok: true, schema_version: 1, result: 'committed', receipt_ref: 's'.repeat(32), replayed: false, warnings: [], data: mkSavedScenario({ name: call.body.input.name }) };
          },
        });
        const cleanMount = h.mount(TrialWorkspaceSession, { initialTarget: { draft_ref: cleanDraft.draft_ref }, onNavigate() {}, onTargetChange() {}, renderAdoption: () => null });
        try {
          await cleanMount.settle();
          click(button(cleanMount.tree, '保存试调方案'));
          await cleanMount.settle();
          const modalCheckboxes = h.walk(cleanMount.tree).filter(n => n.type === 'input' && n.props.type === 'checkbox');
          assert.strictEqual(modalCheckboxes.length, 0, 'B4 Bug 4: 无校验问题且无未安排成员时普通保存窗不显示虚假确认复选框');
          h.walk(cleanMount.tree).find(n => n.type === 'input' && n.props['aria-label'] === '试调方案名称').props.onChange({ target: { value: '干净方案' } });
          await cleanMount.settle();
          assert.strictEqual(button(cleanMount.tree, '确认保存试调方案').props.disabled, false, 'B4 Bug 4: 干净草稿填名后可直接保存');
          click(button(cleanMount.tree, '确认保存试调方案'));
          await cleanMount.settle();
          assert.deepStrictEqual(cleanSaveBodies, [{ name: '干净方案' }]);
        } finally {
          cleanMount.unmount();
        }
        activeFinishDraft = unplannedOnlyDraft;
        const unplannedMount = h.mount(TrialWorkspaceSession, { initialTarget: { draft_ref: unplannedOnlyDraft.draft_ref }, onNavigate() {}, onTargetChange() {}, renderAdoption: () => null });
        try {
          await unplannedMount.settle();
          click(button(unplannedMount.tree, '保存试调方案'));
          await unplannedMount.settle();
          const txt = visible(unplannedMount.tree);
          assert(txt.includes('保存后未安排工序一并保留在方案里。') && !txt.includes('当前校验问题'), 'B4 Bug 4: 仅未安排时按真实状态提示: ' + txt);
        } finally {
          unplannedMount.unmount();
        }

        // (c) 采用成功窗「进入正式计划」与正式根/候选根原地续办
        const candRef = h.reference(2120), newOfficialRef = h.reference(2121), latestOfficialRef = h.reference(2122);
        const navCalls = [];
        const freshBaseline = {
          current: true,
          baseline: cleanDraft.baseline,
          current_official: cleanDraft.baseline,
          message: null,
        };
        const staleBaseline = {
          current: false,
          baseline: cleanDraft.baseline,
          current_official: { plan_ref: latestOfficialRef, version: 3 },
          message: '建草稿时的正式计划已经变了，草稿没有自动切到最新计划。',
        };
        const candDraft = {
          ...cleanDraft,
          draft_ref: h.reference(2123),
          base: { candidate_ref: candRef },
          base_identity: { kind: 'candidate', candidate_ref: candRef, display_name: '候选方案 1', completeness: 'complete' },
          baseline_freshness: freshBaseline,
        };
        let activeContDraft = candDraft, contPreviewMode = 'ok', createPreviewBases = [], plansHandler = null;
        h.serve({
          'GET /api/workbench/v1/trial/drafts/*': () => h.route.envelope(activeContDraft, { snapshot_ref: 'c'.repeat(32), as_of: '2026-10-10T09:00:00' }),
          'POST /api/workbench/v1/trial/drafts/*/save-and-adopt-preview': () => {
            if (contPreviewMode === 'stale') {
              return h.route.envelope({
                draft_ref: activeContDraft.draft_ref,
                validation: { status: 'blocked', can_adopt: false, issues: [{ code: 'trial_baseline_changed', severity: 'blocker', message: '正式计划已更新，请基于当前正式计划重新试调。' }] },
                write_context: { write_token: null, expires_at: null, capabilities: { 'trial.save_and_adopt': false }, blocked_reasons: [{ code: 'trial_baseline_changed', severity: 'blocker', message: '正式计划已更新，请基于当前正式计划重新试调。' }] },
              }, { snapshot_ref: 'a'.repeat(32), as_of: '2026-10-10T09:00:00' });
            }
            return h.route.envelope({
              draft_ref: activeContDraft.draft_ref, baseline: activeContDraft.baseline, task_count: 1,
              impact_summary: { red: 0, orange: 0, yellow: 0, green: 1, neutral: 0 },
              validation: { status: 'valid', can_adopt: true, issues: [] },
              write_context: { write_token: 'b'.repeat(32), expires_at: new Date(Date.now() + 600000).toISOString(), capabilities: { 'trial.save_and_adopt': true }, blocked_reasons: [] },
            }, { snapshot_ref: 'a'.repeat(32), as_of: '2026-10-10T09:00:00' });
          },
          'POST /api/workbench/v1/trial/drafts/*/save-and-adopt': () => ({
            ok: true, schema_version: 1, result: 'committed', receipt_ref: 'd'.repeat(32), replayed: false, warnings: [],
            data: { draft_ref: activeContDraft.draft_ref, scenario_ref: h.reference(2124), scenario_name: '采用方案', official_plan: { plan_ref: newOfficialRef, version: 2 }, row_count: 1 },
          }),
          'GET /api/workbench/v1/plans': call => plansHandler ? plansHandler(call) : h.route.envelope({
            plans: [{ plan_ref: latestOfficialRef, display_name: '正式采用方案', version: 3, kind: 'official', is_current_official: true }],
            page: { has_more: false, next_cursor: null },
          }, { snapshot_ref: 'e'.repeat(32), as_of: '2026-10-10T09:00:00' }),
          'POST /api/workbench/v1/trial/drafts/preview': call => {
            createPreviewBases.push(call.body.base);
            return h.route.envelope({
              base: call.body.base, base_identity: { kind: 'official', plan_ref: call.body.base.plan_ref, version: 2, display_name: '正式采用方案' },
              task_count: 1, validation: { constraints_status: 'valid', issues: [] }, issue_subjects: { by_task_ref: {}, by_operation_ref: {} },
              write_context: { write_token: 'f'.repeat(32), expires_at: new Date(Date.now() + 600000).toISOString(), capabilities: { 'trial.create': true }, blocked_reasons: [] },
            }, { snapshot_ref: 'f'.repeat(32), as_of: '2026-10-10T09:00:00' });
          },
          'POST /api/workbench/v1/trial/drafts/*/refresh-preview': () => h.route.envelope({
            draft_ref: activeContDraft.draft_ref, base: { plan_ref: newOfficialRef },
            base_identity: { kind: 'official', plan_ref: newOfficialRef, version: 2, display_name: '正式采用方案' },
            task_count: 1, derivation: { kind: 'refresh', from: activeContDraft.draft_ref, from_name: '旧稿', carried: 1, skipped: [] },
            validation: { constraints_status: 'valid', issues: [] }, issue_subjects: { by_task_ref: {}, by_operation_ref: {} },
            write_context: { write_token: '1'.repeat(32), expires_at: new Date(Date.now() + 600000).toISOString(), capabilities: { 'trial.refresh': true }, blocked_reasons: [] },
          }, { snapshot_ref: '2'.repeat(32), as_of: '2026-10-10T09:00:00' }),
        });

        // c1) 候选根草稿：采用成功 -> 外层带 return_to 时「进入正式计划」传 ('analysis', { follow_latest: true, return_to })；「基于当前正式计划新建试调」带 newOfficialRef 打开新增窗
        const WorkbenchTrialWorkspace = h.module('TrialWorkspace.jsx').WorkbenchTrialWorkspace;
        const trialReturnTo = { view: 'analysis', context: { plan_ref: p1 } };
        const candMount = h.mount(WorkbenchTrialWorkspace, {
          initialTarget: { draft_ref: candDraft.draft_ref, return_to: trialReturnTo },
          onNavigate: (view, ctx) => navCalls.push({ view, ctx }),
          onTargetChange() {},
          renderAdoption: props => w.React.createElement(TrialAdoptionAction, props),
        });
        try {
          await candMount.settle();
          click(button(candMount.tree, '保存并正式采用'));
          await candMount.settle();
          const candPreviewModalText = visible(h.walk(candMount.tree).find(n => n.props && n.props.className && n.props.className.includes('ta-body')));
          assert(candPreviewModalText.includes('这次预检核对的正式计划') && candPreviewModalText.includes('批次影响对比来源') && candPreviewModalText.includes('排产候选《候选方案 1》') && candPreviewModalText.includes('无变化或提前 1 批'), 'R2-A2: 候选根一步采用预检弹窗标明排产候选对比来源且独立保留核对正式计划: ' + candPreviewModalText);
          const taInputs = () => h.walk(h.walk(candMount.tree).find(n => n.props && n.props.className && n.props.className.includes('ta-body'))).filter(n => n.type === 'input');
          taInputs()[0].props.onChange({ target: { value: '候选采用方案' } });
          await candMount.settle();
          taInputs()[1].props.onChange({ target: { value: '王工' } });
          await candMount.settle();
          click(button(candMount.tree, '确认保存并采用'));
          await candMount.settle();
          const candCommittedModalText = visible(h.walk(candMount.tree).find(n => n.props && n.props.className && n.props.className.includes('ta-body')));
          assert(candCommittedModalText.includes('这次预检核对的正式计划') && candCommittedModalText.includes('批次影响对比来源') && candCommittedModalText.includes('排产候选《候选方案 1》') && candCommittedModalText.includes('无变化或提前 1 批'), 'R2-A2: 候选根一步采用确收结果态保留排产候选对比来源: ' + candCommittedModalText);
          click(button(candMount.tree, '进入正式计划'));
          assert.deepStrictEqual(JSON.parse(JSON.stringify(navCalls)), [{ view: 'analysis', ctx: { follow_latest: true, return_to: trialReturnTo } }], 'R1-2: 采用成功窗「进入正式计划」显式携带 follow_latest:true 且保留外层 return_to');
          const contBtn = button(candMount.tree, '基于当前正式计划新建试调');
          assert(contBtn, 'B4 Bug 4: 候选根采用成功窗提供「基于当前正式计划新建试调」');
          click(contBtn);
          await candMount.settle();
          assert.deepStrictEqual(JSON.parse(JSON.stringify(createPreviewBases)), [{ plan_ref: newOfficialRef }], 'B4 Bug 4: 候选根续办显式带入刚发布的新正式计划 plan_ref');
        } finally {
          candMount.unmount();
        }

        // c2) 候选根草稿：baseline_freshness.current=false 且 0 排程冲突 -> 页脚不报假约束冲突、独立展示新版本提示、按钮切换「查看采用条件」、
        //     普通保存窗不出现虚假确认勾选框；页脚与诊断弹窗均提供「基于当前正式计划新建试调」，从目录拉取最新正式头；
        //     在途续办期间改开「保存试调方案」弹窗并输入名称时，在途请求立即中止、晚到响应绝不覆盖保存窗。
        contPreviewMode = 'stale';
        createPreviewBases = [];
        activeContDraft = {
          ...candDraft,
          validation: { constraints_status: 'valid', issues: [] },
          baseline_freshness: staleBaseline,
        };
        const raceCandMount = h.mount(TrialWorkspaceSession, {
          initialTarget: { draft_ref: candDraft.draft_ref },
          onNavigate() {}, onTargetChange() {},
          renderAdoption: props => w.React.createElement(TrialAdoptionAction, props),
        });
        try {
          await raceCandMount.settle();
          const staleFooterText = visible(h.walk(raceCandMount.tree).find(n => n.type === 'footer'));
          assert(staleFooterText.includes('正式计划已更新至第 3 版，当前草稿仅供另存对比'), '基准升版但 0 冲突时页脚独立展示基准更新提示: ' + staleFooterText);
          assert(!staleFooterText.includes('约束检查'), '基准升版但 0 冲突时页脚绝不冒充约束检查有冲突: ' + staleFooterText);
          assert(button(raceCandMount.tree, '查看采用条件') && !button(raceCandMount.tree, '保存并正式采用'), '过期活草稿按钮文案切为诊断型「查看采用条件」');
          const pendingPlans = h.route.deferred();
          let capturedSignal = null;
          plansHandler = call => { capturedSignal = call.signal; return pendingPlans.promise; };
          click(button(raceCandMount.tree, '基于当前正式计划新建试调'));
          await raceCandMount.settle();
          assert(capturedSignal && !capturedSignal.aborted, 'R1-2: 续办目录请求已发出并绑定 AbortSignal');
          click(button(raceCandMount.tree, '保存试调方案'));
          await raceCandMount.settle();
          assert.strictEqual(capturedSignal.aborted, true, 'R1-2: 打开保存窗立即中止在途续办目录请求');
          const staleSaveCheckboxes = h.walk(raceCandMount.tree).filter(n => n.type === 'input' && n.props.type === 'checkbox');
          assert.strictEqual(staleSaveCheckboxes.length, 0, '基准升版但 0 排程冲突且 0 未排工序时普通保存窗绝不显示假校验确认框');
          const saveNameInput = h.walk(raceCandMount.tree).find(n => n.type === 'input' && n.props['aria-label'] === '试调方案名称');
          assert(saveNameInput, 'R1-2: 保存试调方案弹窗已打开');
          saveNameInput.props.onChange({ target: { value: '正在填写的方案名' } });
          await raceCandMount.settle();
          pendingPlans.resolve(h.route.envelope({
            plans: [{ plan_ref: latestOfficialRef, display_name: '正式采用方案', version: 3, kind: 'official', is_current_official: true }],
            page: { has_more: false, next_cursor: null },
          }, { snapshot_ref: 'e'.repeat(32), as_of: '2026-10-10T09:00:00' }));
          await raceCandMount.settle();
          const stillSaveInput = h.walk(raceCandMount.tree).find(n => n.type === 'input' && n.props['aria-label'] === '试调方案名称');
          assert(stillSaveInput && stillSaveInput.props.value === '正在填写的方案名', 'R1-2: 晚到续办响应绝不覆盖已打开的保存窗与已填名称');
          assert(!visible(raceCandMount.tree).includes('从原来源新增试调'), 'R1-2: 晚到续办响应不得弹出新增试调窗');
          assert.deepStrictEqual(createPreviewBases, [], 'R1-2: 被作废的续办请求不得触发建稿预检');
        } finally {
          plansHandler = null;
          raceCandMount.unmount();
        }
        const staleCandMount = h.mount(TrialWorkspaceSession, {
          initialTarget: { draft_ref: candDraft.draft_ref },
          onNavigate() {}, onTargetChange() {},
          renderAdoption: props => w.React.createElement(TrialAdoptionAction, props),
        });
        try {
          await staleCandMount.settle();
          assert(button(staleCandMount.tree, '基于当前正式计划新建试调'), 'B4 Bug 4: 候选根草稿 baseline_freshness.current=false 页脚露出续办入口');
          click(button(staleCandMount.tree, '查看采用条件'));
          await staleCandMount.settle();
          const staleDlgText = visible(staleCandMount.tree);
          assert(staleDlgText.includes('建草稿时的正式计划'), '过期诊断弹窗旧基准标签写明「建草稿时的正式计划」: ' + staleDlgText);
          const dlgButtons = h.walk(staleCandMount.tree).filter(n => n.type === 'button' && visible(n) === '基于当前正式计划新建试调');
          assert(dlgButtons.length >= 2, 'B4 Bug 4: trial_baseline_changed 弹窗内同样提供续办按钮');
          click(dlgButtons[dlgButtons.length - 1]);
          await staleCandMount.settle();
          assert.deepStrictEqual(JSON.parse(JSON.stringify(createPreviewBases)), [{ plan_ref: latestOfficialRef }], 'B4 Bug 4: trial_baseline_changed 续办拉取最新正式头 plan_ref');
        } finally {
          staleCandMount.unmount();
        }

        // c3) 正式根草稿：baseline_freshness.current=false -> 点击「查看采用条件」打开预检弹窗，点击「按最新现场刷新」直接打开刷新弹窗
        activeContDraft = {
          ...cleanDraft,
          draft_ref: h.reference(2125),
          base: { plan_ref: p1 },
          base_identity: { kind: 'official', plan_ref: p1, version: 1, display_name: '正式采用方案' },
          baseline_freshness: staleBaseline,
        };
        const staleOffMount = h.mount(TrialWorkspaceSession, {
          initialTarget: { draft_ref: activeContDraft.draft_ref },
          onNavigate() {}, onTargetChange() {},
          renderAdoption: props => w.React.createElement(TrialAdoptionAction, props),
        });
        try {
          await staleOffMount.settle();
          click(button(staleOffMount.tree, '查看采用条件'));
          await staleOffMount.settle();
          const refreshBtns = h.walk(staleOffMount.tree).filter(n => n.type === 'button' && visible(n) === '按最新现场刷新');
          assert(refreshBtns.length >= 2, 'B4 Bug 4: 正式根 trial_baseline_changed 弹窗提供「按最新现场刷新」');
          click(refreshBtns[refreshBtns.length - 1]);
          await staleOffMount.settle();
          assert(visible(staleOffMount.tree).includes('按最新现场刷新草稿'), 'B4 Bug 4: 正式根续办触发既有「按最新现场刷新草稿」弹窗');
        } finally {
          staleOffMount.unmount();
        }

        // c4) 过期早门采用弹窗合并同修订已确认排程阻断（仅合并 blocker，不叠加 warning）；新鲜草稿完整预检返回自身阻断时不重复叠加
        {
          const warnItem = { code: 'hold_window_override', severity: 'warning', task_ref: taskA.task_ref, message: '这道工序被调进了来源排产的不重排时段，请确认现场能接上。' };
          const blockedStaleDraft = {
            ...candDraft,
            draft_ref: h.reference(2126),
            revision: 1,
            tasks: [taskA, taskB],
            task_count: 2,
            validation: { constraints_status: 'blocked', issues: [symIssue, warnItem] },
            baseline_freshness: staleBaseline,
          };
          const blockedFreshDraft = {
            ...blockedStaleDraft,
            draft_ref: h.reference(2135),
            baseline_freshness: freshBaseline,
          };
          let staleDraftGets = 0;
          h.serve({
            'GET /api/workbench/v1/trial/drafts/*': call => {
              if (call.path.endsWith(blockedStaleDraft.draft_ref)) {
                staleDraftGets += 1;
                return h.route.envelope(blockedStaleDraft, { snapshot_ref: 'g'.repeat(32), as_of: '2026-10-10T09:00:00' });
              }
              return h.route.envelope(blockedFreshDraft, { snapshot_ref: 'g'.repeat(32), as_of: '2026-10-10T09:00:00' });
            },
            'POST /api/workbench/v1/trial/drafts/*/save-and-adopt-preview': call => {
              if (call.path.includes(blockedStaleDraft.draft_ref)) {
                return h.route.envelope({
                  draft_ref: blockedStaleDraft.draft_ref,
                  validation: { status: 'blocked', can_adopt: false, issues: [{ code: 'trial_baseline_changed', severity: 'blocker', message: '正式计划已更新，请基于当前正式计划重新试调。' }] },
                  write_context: { write_token: null, expires_at: null, capabilities: { 'trial.save_and_adopt': false }, blocked_reasons: [{ code: 'trial_baseline_changed', severity: 'blocker', message: '正式计划已更新，请基于当前正式计划重新试调。' }] },
                }, { snapshot_ref: 'h'.repeat(32), as_of: '2026-10-10T09:00:00' });
              }
              return h.route.envelope({
                draft_ref: blockedFreshDraft.draft_ref,
                validation: { status: 'blocked', can_adopt: false, issues: [symIssue] },
                write_context: { write_token: null, expires_at: null, capabilities: { 'trial.save_and_adopt': false }, blocked_reasons: [symIssue] },
              }, { snapshot_ref: 'h'.repeat(32), as_of: '2026-10-10T09:00:00' });
            },
          });
          const earlyMount = h.mount(TrialWorkspaceSession, {
            initialTarget: { draft_ref: blockedStaleDraft.draft_ref },
            onNavigate() {}, onTargetChange() {},
            renderAdoption: props => w.React.createElement(TrialAdoptionAction, props),
          });
          try {
            await earlyMount.settle();
            assert.strictEqual(staleDraftGets, 1);
            click(button(earlyMount.tree, '查看采用条件'));
            await earlyMount.settle();
            assert.strictEqual(staleDraftGets, 1, 'R2-B1: 父查询已知 baseline_freshness.current=false 时点「查看采用条件」不重复重读父草稿');
            const noticeEl = h.walk(h.walk(earlyMount.tree).find(n => n.props && n.props.className && n.props.className.includes('ta-body')))
              .find(n => n.type === 'ul' && n.props && n.props['aria-label'] === '约束问题');
            const noticeTxt = visible(noticeEl);
            const idxBaseline = noticeTxt.indexOf('正式计划已更新');
            const idxOverlap = noticeTxt.indexOf('设备安排重叠。');
            assert(idxBaseline >= 0 && idxOverlap > idxBaseline, 'R1-B2: 过期早门紧接展示同修订排程阻断: ' + noticeTxt);
            assert(noticeTxt.includes('B-SYM-A · 10 粗车') && noticeTxt.includes('关联：B-SYM-B · 20 精铣（分件 P1）'), 'R1-B2: 合并的排程阻断保留完整工序身份与关联标签: ' + noticeTxt);
            assert(!noticeTxt.includes('不重排时段'), 'R1-B2: 过期早门只合并 blocker，不把黄灯 warning 混进阻断区: ' + noticeTxt);
          } finally {
            earlyMount.unmount();
          }
          // 新鲜草稿（无 trial_baseline_changed）走完整预检，直接使用预检自身算出的阻断，不重复叠加
          const fullRedMount = h.mount(TrialWorkspaceSession, {
            initialTarget: { draft_ref: blockedFreshDraft.draft_ref },
            onNavigate() {}, onTargetChange() {},
            renderAdoption: props => w.React.createElement(TrialAdoptionAction, props),
          });
          try {
            await fullRedMount.settle();
            click(button(fullRedMount.tree, '保存并正式采用'));
            await fullRedMount.settle();
            const fullNoticeEl = h.walk(h.walk(fullRedMount.tree).find(n => n.props && n.props.className && n.props.className.includes('ta-body')))
              .find(n => n.type === 'ul' && n.props && n.props['aria-label'] === '约束问题');
            const fullNoticeTxt = visible(fullNoticeEl);
            assert.strictEqual(fullNoticeTxt.split('设备安排重叠。').length - 1, 1, 'R1-B2: 新鲜草稿完整预检不重复叠加草稿阻断: ' + fullNoticeTxt);
          } finally {
            fullRedMount.unmount();
          }
        }

        // c5) R2-B1 正式头升版信号与普通写票统一交由父草稿查询同步：
        //     ① 预检报 trial_baseline_changed 自动触发父草稿重读，页脚升为精确第 3 版、按钮切「查看采用条件」，随后普通「保存」拿新票一次 200 成功；
        //     ② 预检通过后兄弟方案先发布，点确认采用返 409 snapshot_stale（无 conflicts），弹窗保留 409 提示同时父草稿完成重读，关窗后切「查看采用条件」且普通「保存」拿新票一次 200 成功。
        {
          // ① 预检 200 红灯 trial_baseline_changed -> 自动触发父草稿重读
          const syncDraftRef = h.reference(2127);
          const staleToken1 = 't'.repeat(32), freshToken2 = 'u'.repeat(32);
          const savedRef1 = h.reference(2136);
          let syncGets = 0;
          const saveTokens1 = [];
          h.serve({
            'GET /api/workbench/v1/trial/drafts/*': () => {
              syncGets += 1;
              const isFresh = syncGets === 1;
              return h.route.envelope({
                ...candDraft,
                draft_ref: syncDraftRef,
                baseline_freshness: isFresh ? freshBaseline : staleBaseline,
                write_context: {
                  ...candDraft.write_context,
                  write_token: isFresh ? staleToken1 : freshToken2,
                },
              }, { snapshot_ref: (isFresh ? 'i' : 'k').repeat(32), as_of: '2026-10-10T09:00:00' });
            },
            'POST /api/workbench/v1/trial/drafts/*/save-and-adopt-preview': () => h.route.envelope({
              draft_ref: syncDraftRef,
              validation: { status: 'blocked', can_adopt: false, issues: [{ code: 'trial_baseline_changed', severity: 'blocker', message: '正式计划已更新，请基于当前正式计划重新试调。' }] },
              write_context: { write_token: null, expires_at: null, capabilities: { 'trial.save_and_adopt': false }, blocked_reasons: [{ code: 'trial_baseline_changed', severity: 'blocker', message: '正式计划已更新，请基于当前正式计划重新试调。' }] },
            }, { snapshot_ref: 'j'.repeat(32), as_of: '2026-10-10T09:00:00' }),
            'POST /api/workbench/v1/trial/drafts/*/save': call => {
              saveTokens1.push(call.body.write_token);
              assert.strictEqual(call.body.write_token, freshToken2, 'R2-B1 ①: 普通保存必须持有父草稿重读后的新写票');
              return {
                ok: true, schema_version: 1, result: 'committed', receipt_ref: 'e'.repeat(32), replayed: false, warnings: [],
                data: { scenario_ref: savedRef1, name: call.body.input.name },
              };
            },
          });
          const syncMount = h.mount(TrialWorkspaceSession, {
            initialTarget: { draft_ref: syncDraftRef },
            onNavigate() {}, onTargetChange() {},
            renderAdoption: props => w.React.createElement(TrialAdoptionAction, props),
          });
          try {
            await syncMount.settle();
            assert.strictEqual(syncGets, 1);
            assert(!visible(h.walk(syncMount.tree).find(n => n.type === 'footer')).includes('正式计划已'), 'R2-B1 ①: 初开新鲜草稿页脚无过期提示');
            assert(!button(syncMount.tree, '基于当前正式计划新建试调'), 'R2-B1 ①: 初开新鲜候选根草稿页脚不显示续办按钮');
            assert(button(syncMount.tree, '保存并正式采用'), 'R2-B1 ①: 初开新鲜草稿按钮为「保存并正式采用」');
            click(button(syncMount.tree, '保存并正式采用'));
            await syncMount.settle();
            assert.strictEqual(syncGets, 2, 'R2-B1 ①: 预检新发现 trial_baseline_changed 自动触发一次父草稿重读');
            // 弹窗内红灯预检不被父草稿重读清空，仍展示阻断与续办入口
            const dlgBodyTxt = visible(h.walk(syncMount.tree).find(n => n.props && n.props.className && n.props.className.includes('ta-body')));
            assert(dlgBodyTxt.includes('正式计划已更新'), 'R2-B1 ①: 父草稿重读期间保留弹窗内 trial_baseline_changed 阻断明细: ' + dlgBodyTxt);
            click(button(syncMount.tree, '取消'));
            await syncMount.settle();
            const v3Footer = visible(h.walk(syncMount.tree).find(n => n.type === 'footer'));
            assert(v3Footer.includes('正式计划已更新至第 3 版，当前草稿仅供另存对比'), 'R2-B1 ①: 关窗无需手点刷新即展示精确第 3 版文案: ' + v3Footer);
            assert(button(syncMount.tree, '基于当前正式计划新建试调'), 'R2-B1 ①: 候选根页脚立即显示新建入口');
            assert(button(syncMount.tree, '查看采用条件') && !button(syncMount.tree, '保存并正式采用'), 'R2-B1 ①: 采用按钮已切为「查看采用条件」');
            // 立即点普通「保存试调方案」，拿重读后的新写票一次成功
            click(button(syncMount.tree, '保存试调方案'));
            await syncMount.settle();
            h.walk(syncMount.tree).find(n => n.type === 'input' && n.props['aria-label'] === '试调方案名称').props.onChange({ target: { value: '对比方案甲' } });
            await syncMount.settle();
            click(button(syncMount.tree, '确认保存试调方案'));
            await syncMount.settle();
            assert.deepStrictEqual(saveTokens1, [freshToken2], 'R2-B1 ①: 普通保存一次即用新写票 200 成功');
            assert(visible(syncMount.tree).includes('已保存为方案《对比方案甲》。'), 'R2-B1 ①: 页面显示保存成功提示');
          } finally {
            syncMount.unmount();
          }

          // ② 预检通过后兄弟方案先发布 -> 确认采用返 409 snapshot_stale（无 conflicts）-> 弹窗保 409 错误 + 父草稿同步重读 -> 关窗切「查看采用条件」且普通保存一次 200 成功
          const raceDraftRef = h.reference(2137);
          const raceToken1 = 'v'.repeat(32), raceToken2 = 'w'.repeat(32), adoptToken = 'x'.repeat(32);
          const savedRef2 = h.reference(2138);
          let raceGets = 0;
          const saveTokens2 = [];
          h.serve({
            'GET /api/workbench/v1/trial/drafts/*': () => {
              raceGets += 1;
              const isFresh = raceGets === 1;
              return h.route.envelope({
                ...candDraft,
                draft_ref: raceDraftRef,
                baseline_freshness: isFresh ? freshBaseline : staleBaseline,
                write_context: {
                  ...candDraft.write_context,
                  write_token: isFresh ? raceToken1 : raceToken2,
                },
              }, { snapshot_ref: (isFresh ? 'm' : 'n').repeat(32), as_of: '2026-10-10T09:00:00' });
            },
            'POST /api/workbench/v1/trial/drafts/*/save-and-adopt-preview': () => h.route.envelope({
              draft_ref: raceDraftRef,
              baseline: candDraft.baseline,
              task_count: candDraft.task_count,
              validation: { status: 'valid', can_adopt: true, issues: [] },
              impact_summary: { red: 0, orange: 0, yellow: 0, green: 1, neutral: 0 },
              write_context: {
                write_token: adoptToken,
                expires_at: new Date(Date.now() + 15 * 60 * 1000).toISOString(),
                capabilities: { 'trial.save_and_adopt': true },
              },
            }, { snapshot_ref: 'o'.repeat(32), as_of: '2026-10-10T09:00:00' }),
            'POST /api/workbench/v1/trial/drafts/*/save-and-adopt': () =>
              h.route.json(h.route.failure('snapshot_stale', '正式计划已更新，请重新核对这份试调草稿。'), 409),
            'POST /api/workbench/v1/trial/drafts/*/save': call => {
              saveTokens2.push(call.body.write_token);
              assert.strictEqual(call.body.write_token, raceToken2, 'R2-B1 ②: 409 snapshot_stale 后普通保存必须持有父草稿重读后的新写票');
              return {
                ok: true, schema_version: 1, result: 'committed', receipt_ref: 'f'.repeat(32), replayed: false, warnings: [],
                data: { scenario_ref: savedRef2, name: call.body.input.name },
              };
            },
          });
          const unsubRaceGuard = WorkbenchGuards.subscribe(p => { if (p) WorkbenchGuards.resolvePrompt(p.id, true); });
          const raceMount = h.mount(TrialWorkspaceSession, {
            initialTarget: { draft_ref: raceDraftRef },
            onNavigate() {}, onTargetChange() {},
            renderAdoption: props => w.React.createElement(TrialAdoptionAction, props),
          });
          try {
            await raceMount.settle();
            assert.strictEqual(raceGets, 1);
            click(button(raceMount.tree, '保存并正式采用'));
            await raceMount.settle();
            assert.strictEqual(raceGets, 1, 'R2-B1 ②: 绿灯预检不触发额外父草稿重读');
            const nameInput = h.walk(raceMount.tree).find(n => n.type === 'input' && n.props['aria-label'] === '试调方案名称');
            nameInput.props.onChange({ target: { value: '竞态方案' } });
            await raceMount.settle();
            const handlerInputs = h.walk(raceMount.tree).filter(n => n.type === 'input' && n.props['aria-label'] !== '试调方案名称');
            handlerInputs[handlerInputs.length - 1].props.onChange({ target: { value: '张工' } });
            await raceMount.settle();
            click(button(raceMount.tree, '确认保存并采用'));
            await raceMount.settle();
            assert.strictEqual(raceGets, 2, 'R2-B1 ②: 确认采用遇 409 snapshot_stale 自动触发父草稿重读');
            const errDlgTxt = visible(h.walk(raceMount.tree).find(n => n.props && n.props.className && n.props.className.includes('ta-body')));
            assert(errDlgTxt.includes('正式计划已更新，请重新核对这份试调草稿。'), 'R2-B1 ②: 弹窗保留真实 409 snapshot_stale 错误提示: ' + errDlgTxt);
            assert(button(raceMount.tree, '确认保存并采用').props.disabled, 'R2-B1 ②: 409 后采用票已撤下，确认按钮禁用');
            // 关窗后页脚与按钮已同步为最新 v3，直接普通保存一次即 200 成功
            click(button(raceMount.tree, '取消'));
            await raceMount.settle();
            const raceFooter = visible(h.walk(raceMount.tree).find(n => n.type === 'footer'));
            assert(raceFooter.includes('正式计划已更新至第 3 版，当前草稿仅供另存对比'), 'R2-B1 ②: 关窗后页脚已更新至第 3 版: ' + raceFooter);
            assert(button(raceMount.tree, '查看采用条件') && !button(raceMount.tree, '保存并正式采用'), 'R2-B1 ②: 关窗后入口已切为「查看采用条件」');
            click(button(raceMount.tree, '保存试调方案'));
            await raceMount.settle();
            h.walk(raceMount.tree).find(n => n.type === 'input' && n.props['aria-label'] === '试调方案名称').props.onChange({ target: { value: '另存对比乙' } });
            await raceMount.settle();
            click(button(raceMount.tree, '确认保存试调方案'));
            await raceMount.settle();
            assert.deepStrictEqual(saveTokens2, [raceToken2], 'R2-B1 ②: 关窗后普通保存拿新写票一次即 200 成功');
            assert(visible(raceMount.tree).includes('已保存为方案《另存对比乙》。'), 'R2-B1 ②: 保存成功提示上屏');
          } finally {
            unsubRaceGuard();
            raceMount.unmount();
          }
        }

        // c6) 已放弃只读草稿（status !== 'editing'）：baselineStale 页脚只写「正式计划已更新至第 N 版」，绝不拼「仅供另存对比」
        {
          for (const [desc, bf, expected] of [
            ['有新版号', staleBaseline, '正式计划已更新至第 3 版'],
          ]) {
            const discDraft = {
              ...cleanDraft,
              draft_ref: h.reference(2128),
              status: 'discarded',
              baseline_freshness: bf,
              write_context: { write_token: null, expires_at: null, capabilities: { 'trial.save': false, 'trial.discard': false, 'trial.change': false }, blocked_reasons: [{ code: 'draft_closed', message: '该草稿已明确放弃，只能读取原记录。' }] },
            };
            h.serve({
              'GET /api/workbench/v1/trial/drafts/*': () => h.route.envelope(discDraft, { snapshot_ref: 'k'.repeat(32), as_of: '2026-10-10T09:00:00' }),
            });
            const discMount = h.mount(TrialWorkspaceSession, {
              initialTarget: { draft_ref: discDraft.draft_ref },
              onNavigate() {}, onTargetChange() {}, renderAdoption: () => null,
            });
            try {
              await discMount.settle();
              const discFooter = visible(h.walk(discMount.tree).find(n => n.type === 'footer'));
              assert(discFooter.includes(expected), 'R1-B2 已放弃草稿(' + desc + ')页脚展示客观版本变化: ' + discFooter);
              assert(!discFooter.includes('仅供另存对比'), 'R1-B2 已放弃草稿(' + desc + ')不可另存，绝不得拼「仅供另存对比」: ' + discFooter);
            } finally {
              discMount.unmount();
            }
          }
        }

        // c7) 黄灯草稿普通保存免冲突勾选（仅 warning 无未安排直接填名保存；warning + 未安排仅提示未安排；blocked 提示当前校验问题）
        {
          const warnOnlyDraft = {
            ...cleanDraft,
            draft_ref: h.reference(2129),
            validation: { constraints_status: 'warning', issues: warnTask.issues },
            unplanned_operations: [],
          };
          const warnAndUnplannedDraft = {
            ...warnOnlyDraft,
            unplanned_operations: unplannedOnlyDraft.unplanned_operations,
          };
          const blockedOnlyDraft = {
            ...cleanDraft,
            draft_ref: h.reference(2130),
            validation: { constraints_status: 'blocked', issues: [symIssue] },
            unplanned_operations: [],
          };
          for (const [label, draftCase, expectBox, expectText, forbidText] of [
            ['仅黄灯', warnOnlyDraft, false, null, '当前校验问题'],
            ['黄灯+未安排', warnAndUnplannedDraft, false, '保存后未安排工序一并保留在方案里。', '当前校验问题'],
            ['有阻断', blockedOnlyDraft, false, '保存后当前校验问题一并保留在方案里。', '未安排工序'],
          ]) {
            h.serve({
              'GET /api/workbench/v1/trial/drafts/*': () => h.route.envelope(draftCase, { snapshot_ref: 'm'.repeat(32), as_of: '2026-10-10T09:00:00' }),
            });
            const finCaseMount = h.mount(TrialWorkspaceSession, {
              initialTarget: { draft_ref: draftCase.draft_ref },
              onNavigate() {}, onTargetChange() {}, renderAdoption: () => null,
            });
            try {
              await finCaseMount.settle();
              click(button(finCaseMount.tree, '保存试调方案'));
              await finCaseMount.settle();
              const modalBody = h.walk(finCaseMount.tree).find(n => n.props && n.props.className === 'trial-modal-body');
              const boxes = h.walk(modalBody).filter(n => n.type === 'input' && n.props.type === 'checkbox');
              assert.strictEqual(boxes.length, expectBox ? 1 : 0, 'R1-B2 Finish(' + label + ') 勾选框数量');
              const txt = visible(modalBody);
              if (expectText) assert(txt.includes(expectText), 'R1-B2 Finish(' + label + ') 文案: ' + txt);
              if (forbidText) assert(!txt.includes(forbidText), 'R1-B2 Finish(' + label + ') 禁用文案: ' + txt);
              if (!expectBox) {
                h.walk(finCaseMount.tree).find(n => n.type === 'input' && n.props['aria-label'] === '试调方案名称').props.onChange({ target: { value: '黄灯方案' } });
                await finCaseMount.settle();
                assert.strictEqual(button(finCaseMount.tree, '确认保存试调方案').props.disabled, false, 'R1-B2 Finish(仅黄灯): 填名称即启用保存');
              }
            } finally {
              finCaseMount.unmount();
            }
          }
        }

        // (d) TrialDetails 暂停让机下界：展示暂停原因/登记时间/余段数量/余段最早可排时刻，传 min 属性并在 submit（unconfirmed 之后）拦早于下界输入
        h.setStub('TrialDetails.jsx', undefined);
        const TrialDetailsMod = h.module('TrialDetails.jsx').TrialDetails;
        const m1Ref = h.reference(2131), o1Ref = h.reference(2132), ot1Ref = h.reference(2133), pTaskRef = h.reference(2134);
        const pausedTask = {
          ...wsDraft.tasks[0],
          task_ref: pTaskRef,
          source: 'internal',
          op_type_ref: ot1Ref,
          machine_ref: m1Ref,
          operator_ref: o1Ref,
          machine_label: '车床1',
          operator_label: '张工',
          start: '2026-09-10T11:00:00',
          end: '2026-09-10T14:00:00',
          edit_context: {
            can_change: true,
            blocked_reasons: [],
            pause_constraint: {
              paused_at: '2026-09-10T10:00:00',
              reason: '紧急让机',
              pause_release_at: '2026-09-10T10:30:00',
              slot_quantity: 40,
            },
          },
          predecessor_refs: [],
          predecessor_operation_refs: [],
          issues: [],
          data_gaps: [],
          operation_effort: wsDraft.tasks[0].operation_effort,
        };
        const pausedDraft = {
          ...cleanDraft,
          tasks: [pausedTask],
          resources: {
            machines: [{ ref: m1Ref, business_code: 'M1', label: '车床1', status: 'active' }],
            operators: [{ ref: o1Ref, business_code: 'O1', label: '张工', status: 'active' }],
            authorizations: [{ machine_ref: m1Ref, operator_ref: o1Ref }],
            machines_by_op_type: { [ot1Ref]: [m1Ref] },
            operators_by_op_type_machine: { [ot1Ref]: { [m1Ref]: [o1Ref] } },
          },
        };
        const pauseExecCalls = [], pauseReplayCalls = [];
        const pauseCommands = {
          busy: false, blocked: false, unconfirmed: false, error: null, refreshing: false,
          clearRejection() {},
          execute: async payload => { pauseExecCalls.push(payload); return true; },
          replay: async () => { pauseReplayCalls.push(true); return true; },
          abandon() {},
        };
        const pauseBasis = { usable: () => true };
        const pauseMount = h.mount(TrialDetailsWithSession, {
          data: pausedDraft, selected: null, commands: pauseCommands, basis: pauseBasis,
          onSelect() {}, onRecheck: async () => true, guardOwner: 'pause-guard',
          inspectFocus: { current: null }, onCollapse() {},
        });
        try {
          await pauseMount.settle();
          const asideNode = h.walk(pauseMount.tree).find(n => n.type === 'aside');
          if (asideNode && asideNode.dom) asideNode.dom.scrollIntoView = () => {};
          pauseMount.render({
            data: pausedDraft, selected: pTaskRef, commands: pauseCommands, basis: pauseBasis,
            onSelect() {}, onRecheck: async () => true, guardOwner: 'pause-guard',
            inspectFocus: { current: null }, onCollapse() {},
          });
          await pauseMount.settle();
          const detailText = visible(pauseMount.tree);
          assert(detailText.includes('紧急让机') && detailText.includes('40') && detailText.includes('2026-09-10 10:30:00'), '暂停抽屉详情提示区展示原因、剩余件数与余段最早可排时刻: ' + detailText);
          click(button(pauseMount.tree, '调整此工序'));
          await pauseMount.settle();
          const startInput = h.walk(pauseMount.tree).find(n => n.type === 'input' && n.props['aria-label'] === '调整开工');
          assert.strictEqual(startInput.props.min, '2026-09-10T10:30:00', '调整开工输入框传递 pause_release_at 作为 min 下界');
          startInput.props.onChange({ target: { value: '2026-09-10T09:50:00' } });
          await pauseMount.settle();
          const formNode = h.walk(pauseMount.tree).find(n => n.type === 'form' && n.props.className === 'tt-editor');
          await formNode.props.onSubmit({ preventDefault() {} });
          await pauseMount.settle();
          assert.strictEqual(pauseExecCalls.length, 0, '手输早于 pause_release_at 时本地拦截，不发 change 请求');
          assert(visible(pauseMount.tree).includes('不能早于余段最早可排时刻'), '手输早于下界时给出明确本地提示: ' + visible(pauseMount.tree));
          // unconfirmed 重放分支优先于本地表单下界校验
          pauseCommands.unconfirmed = true;
          pauseMount.render({
            data: pausedDraft, selected: pTaskRef, commands: { ...pauseCommands }, basis: pauseBasis,
            onSelect() {}, onRecheck: async () => true, guardOwner: 'pause-guard',
            inspectFocus: { current: null }, onCollapse() {},
          });
          await pauseMount.settle();
          const replayForm = h.walk(pauseMount.tree).find(n => n.type === 'form' && n.props.className === 'tt-editor');
          await replayForm.props.onSubmit({ preventDefault() {} });
          await pauseMount.settle();
          assert.strictEqual(pauseReplayCalls.length, 1, 'commands.unconfirmed 重放分支必须先于暂停下界校验执行');
        } finally {
          pauseMount.unmount();
        }
      }
      // 38) P6 A10/B6 + P8 A5/A6：
      //     (a) 已结案无槽工序（仅在 comparison.preparation_common.closed_out_operations 中）在 TrialResults 约束问题页签与 TrialAdoptionAction 采用弹窗均经 TrialContract.taskIndexes 解析出准确工序标题（不退成「批次 B2」）；
      //     (b) 已存方案 TrialAdoptionAction 采用预检返回 impact_summary 时在弹窗展示五档汇总条；
      //     (c) TrialResults 与 TrialExport.csv 直读可空 machine_change_count（null/0/>0 三态保真）。
      {
        const TrialAdoptionActionMod = h.module('TrialAdoptionAction.jsx').TrialAdoptionAction;
        const TrialExportMod = h.module('TrialExport.js').TrialExport;
        const closedOpRef = h.reference(2901);
        const closedOutRow = { operation_ref: closedOpRef, batch_ref: b1, batch_id: 'B-6', sequence: 30, process_label: '热处理', piece_id: 'A' };
        const closedIssue = { code: 'closed_out_issue', severity: 'blocker', operation_ref: closedOpRef, batch_id: 'B-6', message: '已结案无槽工序约束提醒。' };
        const a10ScenarioRef = h.reference(2902);
        const mkDeliverySide = () => ({
          completion_state: 'complete', planned_finish: '2026-10-10T10:00:00', partial_planned_finish: null,
          ordinary_unscheduled_operation_count: 0, deferred_operation_count: 0, risk: 'on_time', delay_hours: 0, delivery_source: 'plan',
        });
        const mkImpactRow = (refNum, batchId, overrides = {}) => ({
          batch_ref: h.reference(refNum), batch_id: batchId, part_name: '零件' + batchId, part_label: 'P · ' + batchId,
          quantity: 10, priority: 'normal', due_date: '2026-10-12', due_state: 'specified', due_issue: null,
          color_tier: 'green', is_pinned: false, still_overdue: false, due_date_changed: false,
          attribution_kind: 'plan_difference', reason_code: null, membership_state: 'both',
          comparable: true, old_finish_at: '2026-10-10T10:00:00', new_finish_at: '2026-10-10T10:00:00', shift_hours: 0,
          op_changes_state: 'complete', op_changed: 0, op_total: 1, machine_change_count: 0,
          before: mkDeliverySide(), after: mkDeliverySide(), ...overrides,
        });
        const a10Scenario = mkSavedScenario({
          scenario_ref: a10ScenarioRef,
          name: 'A10/A6/A5 验证方案',
          unplanned_operations: [],
          validation: { constraints_status: 'blocked', issues: [closedIssue] },
          impacts: [
            mkImpactRow(2911, 'B-MC-POS', { color_tier: 'yellow', op_changed: 2, op_total: 2, machine_change_count: 2 }),
            mkImpactRow(2912, 'B-MC-ZERO'),
            mkImpactRow(2913, 'B-MC-NULL', {
              color_tier: 'neutral', op_changes_state: 'unavailable', op_changed: 0, op_total: 0, machine_change_count: null,
              after: null, comparable: false, new_finish_at: null, shift_hours: null, membership_state: 'reference_only',
            }),
          ],
          impact_summary: { red: 0, orange: 0, yellow: 1, green: 1, neutral: 1 },
          comparison: {
            ...wsDraft.comparison,
            preparation_common: { ...wsDraft.comparison.preparation_common, closed_out_operations: [closedOutRow] },
          },
        });
        // (a) + (c) TrialResults：交付页签直读可空 machine_change_count；切到约束问题页签时解析 closed_out_operations 标题
        const a10Mark = w.localStorage.writes.length;
        const a10ResMount = h.mount(TrialResults.Results, { data: a10Scenario, adoptions: 0, onSelect() {}, onNavigate() {} });
        try {
          await a10ResMount.settle();
          const deliveryTable = h.walk(a10ResMount.tree).find(n => n.type === 'table' && n.props['aria-label'] === '批次交付对比');
          const deliveryRows = h.walk(deliveryTable).filter(n => n.type === 'tr').slice(1);
          assert(visible(deliveryRows[0]).includes('换设备 2 道') && h.walk(deliveryRows[0]).some(n => n.props && n.props['data-impact-machine-changes']), 'A5: TrialResults 直读 machine_change_count=2 显示换设备徽章: ' + visible(deliveryRows[0]));
          assert(!h.walk(deliveryRows[1]).some(n => n.props && n.props['data-impact-machine-changes']), 'A5: TrialResults machine_change_count=0 不显换设备徽章');
          assert(!h.walk(deliveryRows[2]).some(n => n.props && n.props['data-impact-machine-changes']), 'A5: TrialResults machine_change_count=null 不显换设备徽章');
          click(h.walk(a10ResMount.tree).find(n => n.type === 'button' && n.props.role === 'tab' && visible(n).startsWith('约束问题')));
          await a10ResMount.settle();
          const issuesTable = h.walk(a10ResMount.tree).find(n => n.type === 'table' && n.props['aria-label'] === '约束问题');
          const issuesText = visible(issuesTable);
          assert(issuesText.includes('B-6 · 30 热处理（分件 A）') && !issuesText.includes('批次 B-6'), 'A10: TrialResults 约束问题页签应解析 closed_out_operations 工序标题: ' + issuesText);
          assert.strictEqual(h.walk(issuesTable).filter(n => n.type === 'button').length, 0, 'A10: 无槽已结案工序不生成假定位按钮');
          const TrialContractMod = h.module('TrialContract.js').default;
          const origTaskIndexes = TrialContractMod.taskIndexes;
          let indexCalls = 0;
          TrialContractMod.taskIndexes = (...args) => { indexCalls += 1; return origTaskIndexes(...args); };
          try {
            a10ResMount.render({ data: { ...a10Scenario, validation: { constraints_status: 'valid', issues: [] } }, adoptions: 0, onSelect() {}, onNavigate() {} });
            await a10ResMount.settle();
            assert.strictEqual(indexCalls, 0, 'R2-A7 B档: 约束问题页签零问题时不调用 TrialContract.taskIndexes');
            assert(visible(a10ResMount.tree).includes('约束检查：'), 'R2-A7 B档: 零问题时仍展示约束检查状态');
          } finally {
            TrialContractMod.taskIndexes = origTaskIndexes;
          }
        } finally {
          a10ResMount.unmount();
          keysWrittenSince(a10Mark).forEach(key => w.localStorage.removeItem(key));
        }
        // 批次对比里可定位到甘特的批次按钮写的是批次号，打印时随表保留。
        const batchFocusMark = w.localStorage.writes.length;
        const batchFocusMount = h.mount(TrialResults.Results, {
          data: { ...a10Scenario, scenario_ref: h.reference(2903), impacts: [mkImpactRow(2911, 'B-6', { batch_ref: b1 })],
            impact_summary: { red: 0, orange: 0, yellow: 0, green: 1, neutral: 0 } },
          adoptions: 0, onSelect() {}, onFocusGantt() {}, onNavigate() {},
        });
        try {
          await batchFocusMount.settle();
          const batchBtn = h.walk(batchFocusMount.tree).find(n => n.type === 'button' && visible(n) === 'B-6');
          assert(batchBtn && batchBtn.props['data-wb-print-value'], '批次对比的批次按钮写的是批次号，打印时随表保留');
        } finally {
          batchFocusMount.unmount();
          keysWrittenSince(batchFocusMark).forEach(key => w.localStorage.removeItem(key));
        }
        // (c) TrialExport.csv：machine_change_count 保留空 / 否 / 是三态
        const csvLines = TrialExportMod.csv(a10Scenario).text.replace(/^\uFEFF/, '').trim().split('\r\n')
          .map(line => line.split(',').map(cell => cell.replace(/^"|"$/g, '')));
        const mcCol = csvLines[0].indexOf('换设备');
        assert(mcCol >= 0, 'CSV 包含「换设备」列');
        assert.strictEqual(csvLines[1][mcCol], '是', 'A5 CSV: machine_change_count=2 导出「是」');
        assert.strictEqual(csvLines[2][mcCol], '否', 'A5 CSV: machine_change_count=0 导出「否」');
        assert.strictEqual(csvLines[3][mcCol], '', 'A5 CSV: machine_change_count=null 导出空串');
        // 计数两列：换设备工序数直写 machine_change_count（null 留空、0 写 0）；调整工序数只在工序比较完整时写 op_changed，其余留空。
        const countsOf = name => csvLines.slice(1).map(cells => cells[csvLines[0].indexOf(name)]);
        assert.deepStrictEqual(countsOf('换设备工序数'), ['2', '0', ''], 'P8-B5 CSV: 换设备工序数保留 2 / 0 / 空三态');
        assert.deepStrictEqual(countsOf('调整工序数'), ['2', '0', ''], 'P8-B5 CSV: 调整工序数只在 op_changes_state=complete 时写数');

        // (a) + (b) 真实 TrialAdoptionAction（已存方案）：阻断预检展示 closed_out_operations 标题，通过预检展示 impact_summary 五档汇总条
        let previewMode = 'blocked';
        const previewExpiry = new Date(Date.now() + 15 * 60 * 1000).toISOString();
        h.serve({
          'POST /api/workbench/v1/trial/scenarios/*/adopt-preview': () => h.route.envelope(
            previewMode === 'blocked'
              ? {
                scenario_ref: a10ScenarioRef, draft_ref: d1, baseline: { plan_ref: p1, version: 1 },
                task_count: 2, scenario_task_count: 2,
                validation: { status: 'blocked', can_adopt: false, issues: [closedIssue] },
                write_context: { write_token: 'B'.repeat(32), expires_at: previewExpiry, capabilities: { 'trial.scenario.adopt': true }, blocked_reasons: [] },
              }
              : {
                scenario_ref: a10ScenarioRef, draft_ref: d1, baseline: { plan_ref: p1, version: 1 },
                task_count: 2, scenario_task_count: 2,
                impact_summary: a10Scenario.impact_summary,
                validation: { status: 'valid', can_adopt: true, issues: [] },
                write_context: { write_token: 'V'.repeat(32), expires_at: previewExpiry, capabilities: { 'trial.scenario.adopt': true }, blocked_reasons: [] },
              },
            { as_of: '2026-10-10T09:00:00' },
          ),
        });
        const a10AdoptMount = h.mount(TrialAdoptionActionMod, { data: a10Scenario, disabled: false, onAdopted() {}, onNavigate() {} });
        try {
          await a10AdoptMount.settle();
          click(button(a10AdoptMount.tree, '采用方案'));
          await a10AdoptMount.settle();
          const blockedModalText = visible(a10AdoptMount.tree);
          assert(blockedModalText.includes('B-6 · 30 热处理（分件 A）') && !blockedModalText.includes('批次 B-6'), 'A10: TrialAdoptionAction 弹窗应解析 closed_out_operations 工序标题: ' + blockedModalText);
          assert(blockedModalText.includes('建草稿时的正式计划') && !blockedModalText.includes('批次影响对比来源'), 'R2-A2: 阻断预检态保留建草稿时的正式计划标签且不显示对比来源: ' + blockedModalText);
          previewMode = 'valid';
          click(button(a10AdoptMount.tree, '重新预检'));
          await a10AdoptMount.settle();
          const validModalText = visible(a10AdoptMount.tree);
          assert(validModalText.includes('这次预检核对的正式计划') && validModalText.includes('批次影响对比来源') && validModalText.includes('正式采用方案 · v1'), 'R2-A2: 正式计划根已存方案采用预检标明对比来源并独立保留核对正式计划: ' + validModalText);
          assert(['新增超期 0 批', '超期加剧 0 批', '顺延或换设备 1 批', '无变化或提前 1 批', '不可比或待排齐 1 批'].every(tier => validModalText.includes(tier)), 'A6: 已存方案采用预检带回与方案详情同一份落盘 impact_summary，弹窗五档汇总条与方案详情一致: ' + validModalText);
        } finally {
          a10AdoptMount.unmount();
        }
      }
      // 33) Pillar 5: 试调持续编辑会话（三路合并冲突保留原值/本地/最新且保持脏守卫、换设备清理无授权人员、干净编辑态零弹窗切工序、
      //     草稿名预填与脏守卫基线、WorkbenchPlanImpact「全部 N 批」vs「全部」与试调隐藏方案差徽章/空档位重置）。
      {
        const WorkbenchPlanImpact = h.module('WorkbenchPlanImpact.jsx');
        const fullStrip = h.render(WorkbenchPlanImpact.ImpactSummaryStrip, {
          summary: { red: 1, orange: 2, yellow: 0, green: 3, neutral: 1 }, activeTier: 'all', onSelectTier() {},
        });
        assert(visible(fullStrip).includes('全部 7 批'), 'Pillar 5: summary 非空时「全部」芯片显示总数');
        const nullStrip = h.render(WorkbenchPlanImpact.ImpactSummaryStrip, {
          summary: null, activeTier: 'all', onSelectTier() {},
        });
        assert(h.walk(nullStrip).some(n => n.type === 'button' && visible(n) === '全部'), 'Pillar 5: summary 为 null 时「全部」芯片保持纯文本不误显 0 批');
        const trialHiddenAttr = h.render(WorkbenchPlanImpact.ImpactBadges, {
          tier: 'green', priority: 'normal', isPinned: false, stillOverdue: false, dueDateChanged: false,
          attributionKind: 'plan_difference', reasonCode: null, machineChangeCount: 0, showAttribution: false,
        });
        assert(!h.walk(trialHiddenAttr).some(n => n.props && n.props['data-impact-attribution']), 'Pillar 5: TrialResults 隐藏恒同「方案差」徽章');

        // 换设备清理无授权人员（仅在 machine select onChange 触发，不在 open 初始化清空）
        const o3 = h.reference(399);
        const mChangeDraft = {
          ...wsDraft,
          resources: {
            ...wsDraft.resources,
            machines: [
              { ref: m1, business_code: 'M1', label: '机床一' },
              { ref: m2, business_code: 'M2', label: '机床二' },
            ],
            operators: [
              { ref: o1, business_code: 'O1', label: '人员一' },
              { ref: o3, business_code: 'O3', label: '人员三' },
            ],
            machines_by_op_type: { [ot1]: [m1, m2] },
            operators_by_op_type_machine: { [ot1]: { [m1]: [o1], [m2]: [o3] } },
          },
          tasks: [{ ...blockTask, machine_ref: m1, operator_ref: o1 }],
        };
        const mChangeMount = h.mount(TrialDetailsWithSession, {
          data: mChangeDraft, selected: blockTask.task_ref,
          commands: { busy: false, blocked: false, unconfirmed: false, error: null, clearRejection() {}, execute: async () => true, replay: async () => true },
          basis: { usable: () => true }, onSelect() {}, onRecheck: async () => true,
          guardOwner: 'p5-mchange', inspectFocus: { current: null }, onCollapse() {},
        });
        try {
          await mChangeMount.settle();
          click(button(mChangeMount.tree, '调整此工序'));
          await mChangeMount.settle();
          const mSel = () => h.walk(mChangeMount.tree).find(n => n.type === 'select' && n.props['aria-label'] === '调整设备');
          const oSel = () => h.walk(mChangeMount.tree).find(n => n.type === 'select' && n.props['aria-label'] === '调整人员');
          assert.strictEqual(oSel().props.value, o1);
          mSel().props.onChange({ target: { value: m2 } });
          await mChangeMount.settle();
          assert.strictEqual(oSel().props.value, '', 'Pillar 5: 切换至新设备后原人员不在新设备授权池中时自动清空为 null');
        } finally {
          mChangeMount.unmount();
        }

        // 三路合并冲突保留原值/本地/最新三值且保持脏守卫不误放行；干净编辑态切工序零弹窗；Finish 弹窗预填草稿名且未改名取消零弹窗
        let p5Version = 1;
        let p5Select = null, p5Toggle = null;
        h.setStub('TrialDetails.jsx', undefined);
        h.setStub('TrialGantt.jsx', Object.assign(props => {
          p5Select = props.onInspect; p5Toggle = props.onToggleDetails; return null;
        }, { resourceNames: () => r => r, drawableResourceLanes: () => ({ batch: new Set(), machine: new Set(), operator: new Set() }) }));
        const p5Expiry = () => new Date(Date.now() + 15 * 60 * 1000).toISOString();
        h.serve({
          'GET /api/workbench/v1/trial/drafts/*': () => h.route.envelope({
            ...wsDraft,
            name: '急件试调底稿',
            revision: p5Version,
            tasks: [
              warnTask,
              p5Version === 1 ? blockTask : { ...blockTask, start: '2026-10-10T10:30:00', end: '2026-10-10T12:30:00', changed: true, change_kind: 'trial_edit' },
            ],
            write_context: { write_token: (p5Version === 1 ? 'P' : 'Q').repeat(32), expires_at: p5Expiry(), capabilities: { 'trial.save': true, 'trial.discard': true, 'trial.change': true }, blocked_reasons: [] },
          }, { snapshot_ref: 'P'.repeat(32), as_of: '2026-10-10T09:00:00' }),
        });
        const p5Prompts = [];
        const unsubP5 = WorkbenchGuards.subscribe(p => { if (p) p5Prompts.push(p); });
        const p5Mount = h.mount(TrialWorkspaceSession, {
          initialTarget: { draft_ref: d1 }, onNavigate() {}, onTargetChange() {}, renderAdoption: () => null,
        });
        try {
          await p5Mount.settle();
          await p5Toggle();
          await p5Mount.settle();
          await p5Select(tBlock);
          await p5Mount.settle();
          click(button(p5Mount.tree, '调整此工序'));
          await p5Mount.settle();
          // 干净编辑态直接切换其他工序：零弹窗丝滑切换
          await p5Select(tWarn);
          await p5Mount.settle();
          assert.strictEqual(p5Prompts.length, 0, 'Pillar 5: 干净编辑态切工序零弹窗');
          await p5Select(tBlock);
          await p5Mount.settle();
          click(button(p5Mount.tree, '调整此工序'));
          await p5Mount.settle();
          // 修改本地开工时间 -> 后台远端也改了开工时间 -> 触发三路合并冲突
          const startInput = () => h.walk(p5Mount.tree).find(n => n.type === 'input' && n.props['aria-label'] === '调整开工');
          startInput().props.onChange({ target: { value: '2026-10-10T11:00:00' } });
          await p5Mount.settle();
          p5Version = 2;
          click(button(p5Mount.tree, '刷新工序'));
          await p5Mount.settle();
          const conflictBox = h.walk(p5Mount.tree).find(n => n.props && typeof n.props.className === 'string' && n.props.className.includes('tt-merge-conflicts'));
          assert(conflictBox && visible(conflictBox).includes('原值') && visible(conflictBox).includes('本地') && visible(conflictBox).includes('最新'), 'Pillar 5: 三路合并冲突保留并展示原值/本地/最新三值');
          // 即使 form 已被对齐为最新值，未确认冲突前切工序仍触发脏守卫
          const blockedSwitch = p5Select(tWarn);
          await p5Mount.settle();
          assert.strictEqual(p5Prompts.length, 1, 'Pillar 5: 待核对合并冲突保持脏守卫不误放行');
          WorkbenchGuards.resolvePrompt(p5Prompts.at(-1).id, false);
          await blockedSwitch;
          await p5Mount.settle();
          click(button(p5Mount.tree, '已知晓，按最新值继续'));
          await p5Mount.settle();
          await p5Select(tWarn);
          await p5Mount.settle();
          assert.strictEqual(p5Prompts.length, 1, 'Pillar 5: 明确确认冲突后恢复干净可自由切工序');
          // Finish 保存方案弹窗预填 data.name，未改名直接取消不弹脏确认
          click(button(p5Mount.tree, '保存试调方案'));
          await p5Mount.settle();
          const nameInput = h.walk(p5Mount.tree).find(n => n.type === 'input' && n.props['aria-label'] === '试调方案名称');
          assert.strictEqual(nameInput.props.value, '急件试调底稿', 'Pillar 5: 保存方案弹窗预填草稿名称');
          click(button(p5Mount.tree, '取消'));
          await p5Mount.settle();
          assert.strictEqual(p5Prompts.length, 1, 'Pillar 5: 预填草稿名未改时点取消不误弹离开确认');
        } finally {
          unsubP5();
          p5Mount.unmount();
        }

        // Stage 5.4b 分片 C 契约：
        // (1) 三次刷新持续更新 pendingConflicts.fresh、待核对冲突硬阻断提交（按钮禁用+submit 0 请求）；
        // (2) 草稿仍在 editing 但工序因现场报工变只读时保留用户本地草稿与冲突证据且维持脏守卫；
        // (3) 返回信封取消 !historyOrigin 压制（经正式甘特进入试调时直接返回原甘特，同时保留独立返回历史走势）；
        // (4) 外协 separate 显示本道周期（ext_days），仅 merged 显示整组统一周期。
        {
          let cVersion = 1;
          let cCanChange = true;
          const cChangeCalls = [];
          let cSelect = null, cToggle = null;
          h.setStub('TrialDetails.jsx', undefined);
          h.setStub('TrialGantt.jsx', Object.assign(props => {
            cSelect = props.onInspect; cToggle = props.onToggleDetails; return null;
          }, { resourceNames: () => r => r, drawableResourceLanes: () => ({ batch: new Set(), machine: new Set(), operator: new Set() }) }));
          const cExpiry = () => new Date(Date.now() + 15 * 60 * 1000).toISOString();
          h.serve({
            'GET /api/workbench/v1/trial/drafts/*': () => {
              const startByVer = { 1: '2026-10-10T08:00:00', 2: '2026-10-10T10:30:00', 3: '2026-10-10T10:45:00' }[cVersion];
              const taskCur = {
                ...blockTask,
                start: startByVer,
                end: '2026-10-10T12:30:00', changed: true, change_kind: 'trial_edit',
                edit_context: cCanChange
                  ? blockTask.edit_context
                  : { can_change: false, blocked_reasons: [{ code: 'execution_protected', message: '现场已报工，当前工序改为只读。' }], pause_constraint: null },
              };
              return h.route.envelope({
                ...wsDraft,
                revision: cVersion,
                tasks: [warnTask, taskCur],
                write_context: { write_token: String(cVersion).repeat(32), expires_at: cExpiry(), capabilities: { 'trial.save': true, 'trial.discard': true, 'trial.change': true }, blocked_reasons: [] },
              }, { snapshot_ref: String(cVersion).repeat(32), as_of: '2026-10-10T09:00:00' });
            },
            'POST /api/workbench/v1/trial/drafts/*/change': call => {
              cChangeCalls.push(call);
              return h.route.envelope({ draft_ref: d1, status: 'editing', cascaded_successor_count: 0 }, { snapshot_ref: 'Z'.repeat(32), as_of: '2026-10-10T09:10:00' });
            },
          });
          const cNav = [];
          const cPrompts = [];
          const unsubC = WorkbenchGuards.subscribe(p => { if (p) cPrompts.push(p); });
          const ganttReturnWithHistory = {
            view: 'gantt',
            context: {
              plan_ref: p1,
              range_start: '2026-10-10T00:00:00',
              range_end: '2026-10-15T00:00:00',
              return_to: { view: 'analysis', context: { source: 'run_history', history_topic: 'decision_history' } },
            },
          };
          const cMount = h.mount(TrialWorkspaceSession, {
            initialTarget: { draft_ref: d1, return_to: ganttReturnWithHistory },
            onNavigate: (view, ctx) => cNav.push({ view, ctx }),
            onReturn: (view, ctx) => cNav.push({ view, ctx, via: 'return' }),
            onTargetChange() {}, renderAdoption: () => null,
          });
          try {
            await cMount.settle();
            // (3) 经正式甘特（含历史走势上游）进入试调：直接返回按钮走 return_to 回到原甘特，保留独立返回历史走势
            const directBack = button(cMount.tree, '返回来源');
            const histBtn = button(cMount.tree, '返回历史走势');
            assert(directBack && !directBack.props.disabled && histBtn && !histBtn.props.disabled, 'C: 同时保留返回来源与返回历史走势');
            click(directBack);
            assert.strictEqual(cNav.at(-1).view, 'gantt', 'C: 直接返回按钮走 return_to 逐级回到原甘特');
            assert.strictEqual(cNav.at(-1).ctx.range_start, '2026-10-10T00:00:00', 'C: 保留原甘特范围');
            click(histBtn);
            assert.strictEqual(cNav.at(-1).view, 'analysis');
            assert.strictEqual(cNav.at(-1).ctx.source, 'run_history', 'C: 独立返回历史走势按钮正常导航');

            await cSelect(tBlock);
            await cMount.settle();
            click(button(cMount.tree, '调整此工序'));
            await cMount.settle();
            const startInput = () => h.walk(cMount.tree).find(n => n.type === 'input' && n.props['aria-label'] === '调整开工');
            startInput().props.onChange({ target: { value: '2026-10-10T09:00:00' } });
            await cMount.settle();
            // 第二次读取：远端变为 10:30 触发冲突
            cVersion = 2;
            click(button(cMount.tree, '刷新工序'));
            await cMount.settle();
            const conflictText2 = visible(h.walk(cMount.tree).find(n => n.props && typeof n.props.className === 'string' && n.props.className.includes('tt-merge-conflicts')));
            assert(conflictText2.includes('10:30:00'), 'C: 第二次刷新冲突栏显示最新 10:30: ' + conflictText2);
            // 第三次读取：远端变为 10:45（用户未新改本地表单，无新增冲突），冲突栏的「最新」必须同步刷新为 10:45！
            cVersion = 3;
            click(button(cMount.tree, '刷新工序'));
            await cMount.settle();
            const conflictText3 = visible(h.walk(cMount.tree).find(n => n.props && typeof n.props.className === 'string' && n.props.className.includes('tt-merge-conflicts')));
            assert(conflictText3.includes('10:45:00') && !conflictText3.includes('10:30:00'), 'C: 第三次刷新冲突栏同步更新最新远端值为 10:45: ' + conflictText3);
            assert.strictEqual(startInput().props.value, '2026-10-10T10:45:00');
            // 待核对冲突强制阻断提交：按钮禁用 + 直接触发 form onSubmit 也发 0 请求
            assert.strictEqual(button(cMount.tree, '保存调整').props.disabled, true, 'C: 待核对冲突存在时保存调整按钮必须禁用');
            await h.walk(cMount.tree).find(n => n.type === 'form' && n.props.className === 'tt-editor').props.onSubmit({ preventDefault() {} });
            await cMount.settle();
            assert.strictEqual(cChangeCalls.length, 0, 'C: 待核对冲突未清除前 onSubmit 必须硬阻断（0 请求）');
            // 现场报工使工序变只读（草稿仍在 editing）：严禁清空本地修改与未核对冲突，继续阻断提交并保持脏守卫
            startInput().props.onChange({ target: { value: '2026-10-10T11:15:00' } });
            await cMount.settle();
            cCanChange = false;
            click(button(cMount.tree, '刷新工序'));
            await cMount.settle();
            assert.strictEqual(startInput().props.disabled, true, 'C: 报工只读后表单控件禁用');
            assert.strictEqual(startInput().props.value, '2026-10-10T11:15:00', 'C: 报工只读后严禁清空用户已改本地表单');
            assert(h.walk(cMount.tree).some(n => n.props && typeof n.props.className === 'string' && n.props.className.includes('tt-merge-conflicts')), 'C: 报工只读后保留待核对冲突证据');
            assert.strictEqual(button(cMount.tree, '保存调整').props.disabled, true, 'C: 报工只读后阻断新提交');
            const promptsBeforeCancel = cPrompts.length;
            const cancelPromise = click(button(cMount.tree, '取消编辑'));
            await cMount.settle();
            assert.strictEqual(cPrompts.length, promptsBeforeCancel + 1, 'C: 报工只读保留草稿期间取消编辑仍走 WorkbenchGuards 脏守卫');
            WorkbenchGuards.resolvePrompt(cPrompts.at(-1).id, true);
            await cancelPromise;
            await cMount.settle();
          } finally {
            unsubC();
            cMount.unmount();
          }

          // (4) 外协 separate 显示本道周期，merged 显示整组统一周期，彻底消灭「整组周期 暂无数据 天」
          const sepExtTask = mkTask(h.reference(2911), h.reference(2912), 10, [], {
            source: 'external', machine_ref: null, operator_ref: null, supplier_label: '华东外协',
            external_group: { group_ref: h.reference(2913), merge_mode: 'separate', total_days: null },
            hours: { basis: 'calendar_days', days: 3, total_hours: null, quantity: null },
          });
          const mergedExtTask = mkTask(h.reference(2914), h.reference(2915), 20, [], {
            source: 'external', machine_ref: null, operator_ref: null, supplier_label: '华东外协',
            external_group: { group_ref: h.reference(2916), merge_mode: 'merged', total_days: 5 },
            hours: { basis: 'calendar_days', days: 5, total_hours: null, quantity: null },
          });
          const extCycleDraft = { ...wsDraft, tasks: [sepExtTask, mergedExtTask] };
          const extCmds = { busy: false, blocked: false, unconfirmed: false, error: null, clearRejection() {} };
          const sepMount = h.mount(TrialDetailsWithSession, { data: extCycleDraft, selected: sepExtTask.task_ref, commands: extCmds, basis: { usable: () => true }, onSelect() {}, onRecheck: async () => true, guardOwner: 'c-ext-sep', inspectFocus: { current: null }, onCollapse() {} });
          const mergedMount = h.mount(TrialDetailsWithSession, { data: extCycleDraft, selected: mergedExtTask.task_ref, commands: extCmds, basis: { usable: () => true }, onSelect() {}, onRecheck: async () => true, guardOwner: 'c-ext-mrg', inspectFocus: { current: null }, onCollapse() {} });
          try {
            const sepText = visible(sepMount.tree);
            assert(sepText.includes('本道周期 3 天') && !sepText.includes('整组周期 暂无数据 天'), 'C: 外协 separate 显示本道周期且无整组周期暂无数据: ' + sepText);
            const mergedText = visible(mergedMount.tree);
            assert(mergedText.includes('整组合并外协（整组周期 5 天）'), 'C: 外协 merged 显示整组统一周期: ' + mergedText);
          } finally {
            sepMount.unmount();
            mergedMount.unmount();
          }
        }
      }
      checked++;
    } finally {
      h.setStub('TrialGantt.jsx', undefined);
      h.setStub('TrialDetails.jsx', undefined);
      w.fetch = prevFetch;
      w.ResizeObserver = prevResizeObserver;
      w.innerWidth = prevInnerW;
      w.innerHeight = prevInnerH;
    }
  }

  return { notice_checks: checked };
}

const repoRoot = path.join(__dirname, '../..');
// 一个沙箱就是一份浏览器文档：重新加载 WorkbenchNavigation.js，从值班台经真实 navigate 连续打开同一试调方案 count 次，
// 交出每次写下的导航条目。浏览器按 F5 重新打开工作台就是另一份文档；契约体据此核对按条目记的采用记录查看状态不跨条目、不跨文档串台。
function trialDocumentEntries(scenarioRef, count) {
  const code = compile({ sources: [{ path: 'WorkbenchNavigation.js', code: fs.readFileSync(path.join(repoRoot, 'frontend/workbench/app/WorkbenchNavigation.js'), 'utf8') }] }).outputs[0].code;
  const boot = { view: 'dashboard', titles: { dashboard: '值班台', trial: '试调' }, entry_url: '/workbench', trial_url: '/trial',
    navigation_rules: JSON.parse(process.env.WORKBENCH_NAVIGATION_RULES) };
  const location = { href: 'http://localhost/workbench?view=dashboard', origin: 'http://localhost', pathname: '/workbench' };
  const documentHistory = { state: null, replaceState(state) { this.state = state; },
    pushState(state, _title, url) { this.state = state; location.href = location.origin + url; location.pathname = url; } };
  const sandbox = vm.createContext({ window: {}, URL, history: documentHistory, location });
  vm.runInContext(code, sandbox, { filename: 'WorkbenchNavigation.js' });
  const navigation = sandbox.__wbRuntime.getModule('WorkbenchNavigation.js'), entries = [];
  let page = { view: 'dashboard', context: {}, key: 0 };
  for (let index = 0; index < count; index++) {
    page = navigation.navigate(boot, page, 'trial', { scenario_ref: scenarioRef }, false);
    entries.push(page);
  }
  return entries;
}
const scenarioRef = n => n.toString(16).padStart(48, '0');
const result = spawnNodeSync([path.join(__dirname, '../_support/gantt_current_runtime.cjs')], {
  cwd: repoRoot, timeout: 30000,
  input: JSON.stringify({ root: repoRoot, program: `return (${contract.toString()})(h, assert, sourceData);`,
    data: { reloadedTrialEntries: [0, 1].map(() => trialDocumentEntries(scenarioRef(2020), 1)[0]),
      sameDocumentTrialEntries: trialDocumentEntries(scenarioRef(1992), 2) } })
}, 'Notice ownership contract');
console.log(result.stdout);
