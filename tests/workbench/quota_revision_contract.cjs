'use strict';
const assert = require('node:assert/strict'), fs = require('node:fs'), path = require('node:path'), vm = require('node:vm');
const { compile } = require('../../scripts/workbench/compile.cjs');
const { routeFetch, envelope: success, browser, loadTransport } = require('./route_fetch.cjs');
const root = path.resolve(__dirname, '../..'), ref = 'a'.repeat(48), part = 'b'.repeat(48), sample = 'c'.repeat(48);
const React = { createElement: (type, props, ...children) => ({ type, props: { ...props, children } }),
  useState: value => [value, () => {}], useEffect() {}, useMemo: factory => factory(), Fragment: 'fragment' };
const terms = { outcomes: { done: (action, message) => action + message }, actions: {} };
const window = {};
const context = vm.createContext({
  window, React, setTimeout, clearTimeout, AbortController,
  __wbStubs: {
    'ResourceControls.jsx': { Button: 'button', Modal: 'modal', ErrorBox: 'error-box', Field: 'field' },
    'CalibrationControls.jsx': { text: String, amount: String, unitHours: value => value + ' 小时' },
    'WorkbenchFormat.js': { dateTime: String },
    'WorkbenchTerms.js': terms,
    'WorkbenchReferences.jsx': { WorkbenchReference: 'reference' },
    'resource-contract.js': {
      object: value => value !== null && typeof value === 'object' && !Array.isArray(value),
      own: (value, key) => Object.hasOwn(value, key),
    },
    'ProcessContract.js': { externalGroup: () => true },
  },
});
const routes = {}, fetch = routeFetch(routes); browser(context, fetch); loadTransport(context);
const names = ['CalibrationAdoptionAPI.js', 'CalibrationAdoptionControls.jsx', 'ProcessFileContract.js', 'ProcessFilePreview.jsx'];
const built = compile({
  sources: names.map(name => ({ path: name, code: fs.readFileSync(path.join(root, 'frontend/workbench/app', name), 'utf8') })), check_combined: true });
for (const output of built.outputs) vm.runInContext(output.code, context, { filename: path.join(root, 'frontend/workbench/app', output.path) });
const generated = '2026-10-09T09:00:00', input = { reason: '再次核定', declared_operator: '经办人' };
const suggestion = { template_operation_ref: ref, template_revision: 3, template_snapshot: 'current-template', part_ref: part, part_no: 'P1', part_name: 'Part',
  sequence: 1, operation_label: 'Turning', source: 'internal', old_unit_hours: 3, suggested_unit_hours: 6, sample_count: 5, eligible_sample_count: 5,
  candidate_count: 5, excluded_count: 0, sample_refs: Array.from({ length: 5 }, (_, i) => String(i).repeat(48)),
  sample_revisions: [], exclusion_reasons: [], method_version: 'existing-method', suggestion_ref: ref, operation_ref: ref };
suggestion.sample_revisions = suggestion.sample_refs.map(sample_ref => ({ sample_ref, sample_revision: 'sample-' + sample_ref, template_revision: 3, report_revision_refs: [sample] }));
const samples = suggestion.sample_revisions.map(row => ({ ...row, template_operation_ref: ref,
  lineage_evidence_ref: sample, selected: true, eligible: true, effective_processing_hours: 60, completed_quantity: 10, unit_hours: 6,
  unknown_record_count: 0, exclusion_reasons: [], reports: [] }));
const preview = { template_operation_ref: ref, suggestion, generated_at: generated, effect_scope: 'future_template_use_only', samples,
  latest_adoption: { template_operation_ref: ref, adoption_ref: 'd'.repeat(48), new_unit_hours: 3, adopted_at: generated },
  validation: { can_adopt: true, issues: [] }, write_context: { write_token: 'token', expires_at: '2026-10-09T09:15:00', capabilities: { 'calibration.adopt': true }, blocked_reasons: [] } };
const envelope = success(preview, { as_of: generated, snapshot_ref: null });
const receipt = { ok: true, result: 'committed', receipt_ref: 'e'.repeat(32), replayed: false, warnings: [], data: {
  adoption_ref: 'f'.repeat(48), template_operation_ref: ref, request_key: 'calibration-' + ref, ...input, application_operator: 'local',
  adopted_at: generated, generated_at: generated, old_unit_hours: 3, new_unit_hours: 6, template_revision_before: 3, template_revision_after: 4,
  method_version: suggestion.method_version, sample_count: 5, sample_refs: suggestion.sample_refs, sample_revisions: suggestion.sample_revisions,
  effect_scope: 'future_template_use_only' } };
Object.assign(routes, {
  ['POST /api/workbench/v1/calibration/' + ref + '/adopt-preview']: () => envelope,
  ['POST /api/workbench/v1/calibration/' + ref + '/adopt']: call => ({ ...receipt, data: { ...receipt.data, request_key: call.body.request_key } }),
});
function text(node) { if (node == null || typeof node === 'boolean') return ''; if (typeof node !== 'object') return String(node);
  if (Array.isArray(node)) return node.map(text).join(''); if (typeof node.type === 'function') return text(node.type(node.props)); return text(node.props && node.props.children) + (node.type === 'modal' ? text(node.props.footer) : ''); }
(async () => {
  const api = context.__wbRuntime.getModule('CalibrationAdoptionAPI.js');
  const adoptionControls = context.__wbRuntime.getModule('CalibrationAdoptionControls.jsx');
  assert.equal((await api.preview(suggestion)).validation.can_adopt, true);
  assert.equal((await api.adopt(preview, 'token', input, 'calibration-' + 'a'.repeat(48))).data.new_unit_hours, 6);
  const session = { preview, draft: input, busy: false, inactive: false, openReason: '', unconfirmed: false, error: null, refresh() {}, submit() {}, close() {} };
  const dialog = text(adoptionControls.Dialog({ session, detail: { suggestion, samples }, loading: false, stale: false }));
  assert(dialog.includes('以后可以继续人工修改、导入或采用新建议'));
  assert(dialog.includes('确认采用')); assert(!dialog.includes('锁定')); assert(!dialog.includes('不能再改'));
  assert(dialog.includes('上次采用 3') && dialog.includes('本次仍可按当前模板版本采用'), 'A passed check offers adopting again after the last adoption');
  // 检查没通过时同屏写着「当前不能采用」：上次采用的时间与数值照常列出，不再说本次仍可采用。
  const blocked = { ...preview, validation: { can_adopt: false, issues: [{ code: 'template_changed', message: '模板已变化，请刷新后重新检查。' }] } };
  const blockedDialog = text(adoptionControls.Dialog({ session: { ...session, preview: blocked }, detail: { suggestion, samples }, loading: false, stale: false }));
  assert(blockedDialog.includes('当前不能采用') && blockedDialog.includes('上次采用 3'), 'A blocked check still shows the last adoption');
  assert(!blockedDialog.includes('本次仍可按当前模板版本采用'), 'A blocked check never says this adoption can still go ahead');
  const F = context.__wbRuntime.getModule('ProcessFileContract.js');
  const data = { kind: 'hours', rows: [{ row: 2, entity_ref: part, business_code: 'P1', sequence: 1, result: 'committed' }],
    summary: { new: 0, update: 1, unchanged: 0, delete: 0, rejected: 0 }, affected_refs: [part] };
  assert.equal(F.hoursCounts(data).changed, 1); assert(!Object.hasOwn(F.hoursCounts(data), 'skipped'));
  assert.deepEqual(Object.keys(F.confirmInput({ preview_ref: 'p'.repeat(32), affected_groups: [] }, [])).sort(), ['discard_group_refs', 'preview_ref']);
  // 文件导入预览的路线摘要与表单预检同口径：落入多工序默认合并外协段的工序显示周期与合并段依据。
  // 每个差异行自带它那道工序的展示字段；工序号重复时同号的每道工序各占一行，删除行没有工序。
  // 真实的接口、预检契约与预览组件，只替换网络应答；按钮与问题列表是界面基础件。
  const fileRoutes = {}, fileContext = vm.createContext({ window: {}, React, setTimeout, clearTimeout, AbortController,
    __wbStubs: { 'ResourceControls.jsx': { Button: 'button', Issues: 'issues' } } });
  browser(fileContext, routeFetch(fileRoutes));
  for (const output of compile({ sources: ['ProcessAPI.js', 'ProcessFileContract.js', 'ProcessFilePreview.jsx'].map(name =>
    ({ path: name, code: fs.readFileSync(path.join(root, 'frontend/workbench/app', name), 'utf8') })), check_combined: true }).outputs) vm.runInContext(output.code, fileContext, { filename: path.join(root, 'frontend/workbench/app', output.path) });
  // 依据按生产拼接：route_preview._operation 的类别依据，改绑工序由 route_plan._rebind 前置改绑说明，
  // 落入多工序默认合并段的再由 _explain_segments 追加合并段说明。原模板工序由路线新建，工时留空；
  // DUP-01 原 20 序热处理是外协，周期取供应商默认 3.25 天；它的路线重号保存不了，改绑说明只说改好保存后原周期才会被替换。
  const byCategory = '按工种类别匹配；可在归属步骤修改。', segment = '保存后将归入外协段 10 至 20，按统一周期 3.25 天计算一次。';
  const rebind = '名称已改为另一已登记工种，将采用本行的工种、归属、供应商和周期，保存后按新工种重新判定归属与工时。';
  const basis = byCategory + segment, reboundBasis = rebind + basis;
  const internalRebind = '名称已改为另一已登记工种；路线还有错误，本次不会换绑。改好保存后，才会采用本行的工种、归属、供应商和周期，原外协周期 3.25 天改为本行显示的周期。';
  const internalBasis = internalRebind + byCategory;
  // route_plan._report_operation_issues 把每道工序的问题按路线顺序作为 warning 排在路线自身的诊断之后，再把路线在该序的
  // 错误追加进这道工序的问题；改绑说明即 _rebind 记下的 route_operation_rebound 问题。
  const reboundWarning = (sequence, message) => ({ code: 'route_operation_rebound', severity: 'warning', sequence, message });
  const reboundIssue = message => ({ code: 'route_operation_rebound', message });
  const duplicate20 = { code: 'duplicate_sequence', message: '工序号20重复出现，未自动合并或丢弃。' };
  const route = { business_code: 'OUT-01', label: '外协件', remark: null }, duplicate = { business_code: 'DUP-01', label: '重号件', remark: null };
  // 逐道行带后端给出的待选原因 pending（不缺为 null）与这道工序的问题 issues。
  const outsourced = { source_suggestion: 'external', supplier_label: '热处理厂', external_days: 3.25, basis, pending: null, issues: [] };
  const reboundOutsourced = { ...outsourced, basis: reboundBasis, issues: [reboundIssue(rebind)] };
  const rebound = { source_suggestion: 'internal', supplier_label: null, external_days: null, basis: internalBasis, pending: null, issues: [reboundIssue(internalRebind), duplicate20] };
  // 名称未变的工序按 route_plan._retain 保留原工序已选的归属、供应商与周期，依据是保留文案。
  const kept = '保留原工序已选的实际工种“车削”、归属、供应商和工时；本次没有重新套用默认值。';
  const retained = { source_suggestion: 'internal', supplier_label: null, external_days: null, basis: kept, pending: null, issues: [] };
  const unknownBasis = '没有匹配到已登记的工种，归属这一步还要先建档再补齐。';
  // 路线本身有错（重号）不能保存：未登记工种的提示不说“工艺路线可以先保存”（route_preview.UNKNOWN_OP_TYPE_MESSAGES）。
  const unknownMessage = '这个工种还没登记；归属要先建档，暂时不能据此排产。';
  const unknownDiagnostic = { code: 'unknown_op_type', severity: 'warning', sequence: 40, message: unknownMessage };
  const unclassified = { source_suggestion: null, supplier_label: null, external_days: null, basis: unknownBasis,
    pending: { code: 'op_type_required', message: '这道工序还没绑定工种。', candidate_count: null }, issues: [{ code: 'unknown_op_type', message: unknownMessage }] };
  // 含拒绝行的整批预检与正式接口（process_action_context.action_preview）一致：can_confirm 为 false。
  fileRoutes['POST /api/workbench/v1/process-files/route/preview'] = () => success({ kind: 'route', operation: 'process_route_import.confirm',
    preview_ref: 'p'.repeat(32), format: 'xlsx', expires_at: '2026-10-09T09:15:00', can_confirm: false, affected_groups: [],
    columns: [['business_code', '图号'], ['label', '名称'], ['route_raw', '工艺路线'], ['remark', '备注']].map(([key, label]) => ({ key, label })),
    summary: { new: 0, update: 1, unchanged: 0, delete: 0, rejected: 1 },
    rows: [{ row: 2, action: 'update', result: 'update', entity_ref: part, business_code: 'OUT-01', has_batch_reference: false, errors: [],
      before: { ...route, route_raw: '10车削' }, after: { ...route, route_raw: '10热处理20热处理' },
      route_summary: { counts: { operations: 2, recognized: 2, unknown: 0 }, diagnostics: [reboundWarning(10, rebind)], can_confirm_route: true,
        differences: [{ sequence: 10, change: 'changed', before: '车削', after: '热处理', operation: reboundOutsourced },
          { sequence: 20, change: 'added', before: null, after: '热处理', operation: outsourced }] } },
    { row: 3, action: 'update', result: 'rejected', entity_ref: sample, business_code: 'DUP-01', has_batch_reference: false,
      errors: [{ row: 3, code: 'route_invalid', field: 'route_raw', message: '工艺路线无效，这批不能导入。请按下面的逐条提示改好后重新预检。' }],
      before: { ...duplicate, route_raw: '10车削20热处理30检验' }, after: { ...duplicate, route_raw: '10: 车削\n20: 车削\n20: 检验\n40: 未知工序' },
      route_summary: { counts: { operations: 4, recognized: 3, unknown: 1 }, can_confirm_route: false,
        diagnostics: [{ code: 'duplicate_sequence', severity: 'error', sequence: 20, message: '工序号20重复出现，未自动合并或丢弃。' },
          reboundWarning(20, internalRebind), reboundWarning(20, internalRebind), unknownDiagnostic],
        differences: [{ sequence: 10, change: 'retained', before: '车削', after: '车削', operation: retained },
          { sequence: 20, change: 'changed', before: '热处理', after: '车削', operation: rebound },
          { sequence: 20, change: 'changed', before: '热处理', after: '检验', operation: rebound },
          { sequence: 30, change: 'removed', before: '检验', after: null, operation: null },
          { sequence: 40, change: 'added', before: null, after: '未知工序', operation: unclassified }] } }] });
  const body = new FormData();
  const answered = await fileContext.__wbRuntime.getModule('ProcessAPI.js').filePreview('route', 'import', body);
  const expand = node => node == null || typeof node !== 'object' ? node : Array.isArray(node) ? node.map(expand)
    : typeof node.type === 'function' ? expand(node.type(node.props)) : { ...node, props: { ...node.props, children: expand(node.props.children) } };
  const all = (node, match) => node == null || typeof node !== 'object' ? [] : Array.isArray(node) ? node.flatMap(child => all(child, match))
    : (match(node) ? [node] : []).concat(all(node.props.children, match));
  const filePreview = fileContext.__wbRuntime.getModule('ProcessFilePreview.jsx');
  const [routeTable, duplicateTable] = all(expand(filePreview.ProcessFilePreview({ data: answered.data, groups: [], onGroups() {}, disabled: false })),
    node => node.type === 'table' && node.props['aria-label'] === '导入路线工序变化');
  const cells = table => all(table, node => node.type === 'tr').slice(1).map(tr => all(tr, node => node.type === 'td').map(text));
  assert.deepEqual(all(routeTable, node => node.type === 'th').map(text), ['工序号', '处理', '原工序', '导入后工序', '识别归属', '建议供应商', '周期（天）', '依据 / 问题']);
  assert.deepEqual(cells(routeTable),
    [['10', '修改', '车削', '热处理', '外协', '热处理厂', '3.25', reboundBasis], ['20', '新增', '无', '热处理', '外协', '热处理厂', '3.25', basis]]);
  assert.deepEqual(cells(duplicateTable), [['10', '保留', '车削', '车削', '自制', '—', '未填写', kept],
    ['20', '修改', '热处理', '车削', '自制', '—', '未填写', internalBasis], ['20', '修改', '热处理', '检验', '自制', '—', '未填写', internalBasis],
    // 保存不了的路线不会删工序：本稿没列的原工序只说没列。
    ['30', '未列出', '检验', '本稿未列此序', '—', '—', '—', '—'],
    ['40', '新增', '无', '未知工序待选工种', '归属未定', '—', '未填写', unknownBasis]]);
  // 依据之后列出这道工序自己的问题（删除行没有工序，也就没有问题）。
  assert.deepEqual(all(duplicateTable, node => node.type === 'issues').map(node => node.props.issues.map(issue => issue.code)),
    [[], ['route_operation_rebound', 'duplicate_sequence'], ['route_operation_rebound', 'duplicate_sequence'], ['unknown_op_type']]);
  // 待选的那道工序整行高亮，并在等待的那一列写明在等什么；其余行不标。
  const pendingRows = all(duplicateTable, node => node.type === 'tr' && node.props['data-process-pending-choice'] !== undefined);
  assert.deepEqual(pendingRows.map(tr => tr.props['data-process-pending-choice']), ['op_type_required']);
  assert.equal(pendingRows[0].props.style.background, 'var(--ui-warning-bg)');
  const duplicateKeys = all(duplicateTable, node => node.type === 'tr').slice(1).map(tr => tr.props.key);
  assert(duplicateKeys.every(key => key != null) && new Set(duplicateKeys).size === 5, 'Each operation of a repeated sequence renders under its own React key');
  console.log('PASS: prior adoption allows new preview, current and old receipts remain readable, revision scope text and import counts have no permanent lock, file route summary shows merged-segment basis and cycle and every operation of a repeated sequence.');
})().catch(error => { console.error(error); process.exitCode = 1; });
