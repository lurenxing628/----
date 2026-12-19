'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { compile } = require('../../scripts/workbench/compile.cjs');
const { createTreeHost } = require('../_support/hook_host.cjs');
const { browser, routeFetch, envelope, json, failure, deferred } = require('./route_fetch.cjs');

const ROOT = path.resolve(__dirname, '../..');
const APP = path.join(ROOT, 'frontend/workbench/app');
const REACT_SRC = fs.readFileSync(path.join(ROOT, 'static/workbench/vendor/react-18.3.1.production.min.js'), 'utf8');
const ref = n => String(n).padStart(48, 'a');

function compileMap(files) {
  return new Map(
    compile({
      sources: files.map(name => ({ path: name, code: fs.readFileSync(path.join(APP, name), 'utf8') })),
      check_combined: false,
    }).outputs.map(out => [out.path, out.code])
  );
}

function makeReact(ctx) {
  ctx.self = ctx;
  if (!ctx.document) ctx.document = { activeElement: null };
  if (!ctx.getComputedStyle) ctx.getComputedStyle = () => ({ visibility: 'visible' });
  vm.runInContext(REACT_SRC, ctx, { filename: 'react.production.min.js' });
  const baseReact = ctx.React;
  const mountedRoots = new Set();
  const walkSub = node => {
    if (!node || typeof node !== 'object') return [];
    const kids = Array.isArray(node.children) ? node.children : (node.children ? [node.children] : []);
    return [node, ...kids.flatMap(walkSub)];
  };
  const host = createTreeHost(baseReact, {
    refNode: () => {
      const pageContent = { getBoundingClientRect: () => ({ top: 60, bottom: 900 }) };
      const dom = {
        getBoundingClientRect: () => ({ top: 100, bottom: 260 }),
        closest: selector => (selector === '.page-content' ? pageContent : null),
        scrollIntoView() {},
        focus() { ctx.document.activeElement = dom; },
        reportValidity() { return true; },
        contains() { return false; },
        querySelectorAll(selector) {
          if (selector !== '[aria-invalid="true"]') return [];
          let owner = null;
          for (const root of mountedRoots) {
            owner = root.nodes.find(n => n && n.dom === dom);
            if (owner) break;
          }
          if (!owner) return [];
          return walkSub(owner)
            .filter(n => n.props && (n.props['aria-invalid'] === true || n.props['aria-invalid'] === 'true'))
            .map(n => {
              const el = {
                tagName: String(n.type || '').toUpperCase(),
                disabled: Boolean(n.props.disabled),
                parentElement: null,
                getAttribute: name => (name in n.props ? n.props[name] : null),
                closest: () => null,
                getClientRects: () => [{ width: 100, height: 24 }],
                scrollIntoView() {},
                focus() { ctx.document.activeElement = el; },
              };
              return el;
            });
        },
        clientWidth: 640,
      };
      return dom;
    },
  });
  const baseMount = host.mount;
  const trackedHost = {
    ...host,
    mount(component, props) {
      const mounted = baseMount(component, props);
      mountedRoots.add(mounted);
      const baseUnmount = mounted.unmount;
      mounted.unmount = () => {
        mountedRoots.delete(mounted);
        return baseUnmount();
      };
      return mounted;
    },
  };
  const React = { ...baseReact, ...host.hooks };
  ctx.React = React;
  return { React, host: trackedHost };
}

function text(tree) {
  if (tree === null || tree === undefined || typeof tree === 'boolean') return '';
  if (typeof tree !== 'object') return String(tree);
  if (Array.isArray(tree)) return tree.map(text).join(' ');
  return text(tree.children);
}

function makeDistinctCrypto() {
  let seq = 0;
  return {
    getRandomValues(bytes) {
      seq += 1;
      for (let i = 0; i < bytes.length; i += 1) bytes[i] = (seq * 31 + i) & 0xff;
      return bytes;
    },
  };
}

async function testFieldDetailProgressAndPinGuard() {
  const calls = [];
  const files = [
    'shared/contract/kit.js',
    'shared/network/transport.js',
    'shared/session/query.js',
    'shared/session/command-session.js',
    'shared/session/write-basis.js',
    'shared/session/subject-lifecycle.js',
    'shared/session/preview-session.js',
    'shared/session/useImportFlow.js',
    'shared/ui/ImportDialogShell.jsx',
    'WorkbenchTerms.js',
    'WorkbenchFormat.js',
    'WorkbenchDatePickerModel.js',
    'WorkbenchHandlerMemory.js',
    'WorkbenchGuards.js',
    'WorkbenchReferences.jsx',
    'resource-contract.js',
    'resource-api.js',
    'ResourceControls.jsx',
    'FieldContract.js',
    'FieldAPI.js',
    'FieldTable.jsx',
    'FieldDetail.jsx',
    'FieldFiles.jsx',
    'FieldWorkspace.jsx',
  ];
  const map = compileMap(files);
  const storage = new Map([['aps_workbench_handler_v1', '王班长']]);
  const ctx = vm.createContext({
    console, Math, Number, String, Boolean, Array, Object, JSON, Set, Map, Date, RegExp, URL, URLSearchParams, FormData, AbortController, DOMException, Promise,
    setTimeout, clearTimeout,
    localStorage: { getItem: k => (storage.has(k) ? storage.get(k) : null), setItem: (k, v) => storage.set(k, String(v)) },
    addEventListener() {}, removeEventListener() {},
    ResizeObserver: class { observe() {} disconnect() {} },
    innerWidth: 1280, innerHeight: 800,
    crypto: makeDistinctCrypto(),
  });
  ctx.window = ctx;
  const { React, host } = makeReact(ctx);
  const opRef = ref(201), taskRef = ref(202), planRef = ref(203), otherOpRef = ref(204), otherTaskRef = ref(205);
  const sampleReport = {
    report_ref: ref(250), report_no: 'R-001', recorded_plan_relation: 'current',
    completed_quantity: 2, actual_start: '2026-12-05T08:00:00', actual_end: '2026-12-05T09:00:00',
    processing_hours_applicable: true, effective_processing_hours: 1,
    actual_machine_label: 'M1', actual_operator_label: '张三', temporary_cover: false, remark: '',
    correction_history: [], write_context: { write_token: 'w'.repeat(32), capabilities: { supplement: true, correct: true, report_void: true }, blocked_reasons: [] },
  };
  const otherStartReport = {
    report_ref: ref(251), report_no: 'R-002', recorded_plan_relation: 'current',
    completed_quantity: null, actual_start: '2026-12-05T08:30:00', actual_end: null,
    processing_hours_applicable: true, effective_processing_hours: null,
    actual_machine_label: 'M1', actual_operator_label: '张三', temporary_cover: false, remark: '',
    correction_history: [], write_context: { write_token: 'w'.repeat(32), capabilities: { supplement: true, correct: true, report_void: true }, blocked_reasons: [] },
  };
  const partialExecution = {
    execution_state: 'partial', data_quality: 'complete',
    known_completed_quantity: 2, remaining_quantity: 8, unknown_record_count: 0,
    data_gaps: [], reports: [sampleReport], voided_reports: [],
    open_pause: null, finish_estimate: null, closed_out_maintenance: false,
    write_context: { write_token: 'w'.repeat(32), capabilities: { create: true }, blocked_reasons: [] },
  };
  let currentTask = {
    task_ref: taskRef, plan_ref: planRef, operation_ref: opRef,
    batch_id: 'B-FIELD', part_name: '主轴', operation_label: '10 车削', piece_id: null,
    source: 'internal', batch_pinned: true,
    quantity: 10, batch_quantity: 10, quantity_reason: null,
    planned_machine_label: 'M1', planned_operator_label: '张三',
    planned_start: '2026-12-05T08:00:00', planned_end: '2026-12-05T12:00:00',
    execution: { ...partialExecution },
  };
  const otherTask = {
    ...currentTask,
    task_ref: otherTaskRef, operation_ref: otherOpRef,
    batch_id: 'B-OTHER', part_name: '套筒', operation_label: '20 铣削', batch_pinned: false,
    execution: {
      execution_state: 'started', data_quality: 'incomplete',
      known_completed_quantity: 0, remaining_quantity: null, unknown_record_count: 1,
      data_gaps: [{
        code: 'report_fields_missing',
        message: '这条逐次报工还有必填项没填，系统按记录不完整处理，请补齐。',
        report_ref: otherStartReport.report_ref,
        fields: ['actual_end', 'completed_quantity', 'effective_processing_hours'],
      }],
      reports: [otherStartReport], voided_reports: [],
      open_pause: null, finish_estimate: null, closed_out_maintenance: false,
      write_context: { write_token: 'w'.repeat(32), capabilities: { create: true }, blocked_reasons: [] },
    },
  };
  let isCurrentOfficial = true;
  let listTasks = () => [currentTask, otherTask];
  let closedOutBatches = [{ batch_id: 'B-CLOSED', last_version: 2, last_plan_ref: ref(290) }];
  let listReadCount = 0;
  let nextEtaMode = 'ok';
  let nextPauseMode = 'ok';
  let pauseGate = null;
  let onPauseCommit = null;
  let nextCancelMode = 'ok';
  let nextReportCreateMode = 'ok';
  let failListRead = false;
  let nextReportGrants = [];
  const cmdOk = data => ({ ...envelope(data), committed: true, result: 'committed', receipt_ref: 'c'.repeat(32) });
  browser(ctx, routeFetch({
    'POST /api/workbench/v1/execution/tasks': call => {
      listReadCount += 1;
      calls.push({ kind: 'view', body: call.body });
      if (failListRead) return json(failure('service_unavailable', '列表读取失败', { retryable: true }), 503);
      const tasks = listTasks();
      return envelope({
        scope: { plan_ref: planRef, state: 'all' },
        plan: { plan_ref: planRef, display_name: '正式计划 v1', kind: 'official', is_current_official: isCurrentOfficial, version: 1 },
        tasks,
        checked_task: call.body.check_task_ref ? { task_ref: call.body.check_task_ref, in_scope: tasks.some(t => t.task_ref === call.body.check_task_ref) } : undefined,
        page: { number: call.body.page || 1, size: call.body.size || 20, total: 40, pages: 2 },
        summary: {},
        closed_out_batches: closedOutBatches,
      });
    },
    'POST /api/workbench/v1/execution/tasks/*/reports': call => {
      calls.push({ kind: 'report_create', path: call.path, body: call.body });
      if (nextReportCreateMode === 'unknown_503') {
        nextReportCreateMode = 'ok';
        return json(failure('service_unavailable', '报工提交暂不可用，请重试核对。', { retryable: true }), 503);
      }
      const added = nextReportGrants;
      nextReportGrants = [];
      return cmdOk({ machine_permissions_added: added });
    },
    'POST /api/workbench/v1/execution/reports/*/void': call => {
      calls.push({ kind: 'report_void', path: call.path, body: call.body });
      return cmdOk({ state: 'voided', report_ref: call.path.split('/').at(-2) });
    },
    'POST /api/workbench/v1/execution/tasks/*': call => {
      const reqTaskRef = call.path.split('/').at(-1);
      return envelope({ task: listTasks().find(t => t.task_ref === reqTaskRef) || currentTask });
    },
    'POST /api/workbench/v1/execution/operations/*/finish-estimate': call => {
      calls.push({ kind: 'eta', path: call.path, body: call.body });
      if (nextEtaMode === 'field_422') {
        nextEtaMode = 'ok';
        return json(failure('invalid_input', '预计完工时刻必须晚于当前时间。', {
          fields: [{ path: 'estimated_finish_at', message: '预计完工时刻必须晚于当前时间。' }],
        }), 422);
      }
      return cmdOk({ estimated_finish_at: call.body.input.estimated_finish_at });
    },
    'POST /api/workbench/v1/execution/operations/*/pause': async call => {
      calls.push({ kind: 'pause', path: call.path, body: call.body });
      if (pauseGate) {
        const gate = pauseGate;
        pauseGate = null;
        await gate.promise;
      }
      if (nextPauseMode === 'unknown_503') {
        nextPauseMode = 'ok';
        return json(failure('service_unavailable', '服务暂不可用，请重试核对。', { retryable: true }), 503);
      }
      if (nextPauseMode === 'confirmed_409') {
        nextPauseMode = 'ok';
        return json(failure('conflict', '已处于暂停状态。'), 409);
      }
      if (nextPauseMode === 'field_422') {
        nextPauseMode = 'ok';
        return json(failure('invalid_input', '请填写有效的暂停原因。', {
          fields: [{ path: 'reason', message: '请填写有效的暂停原因。' }],
        }), 422);
      }
      if (onPauseCommit) onPauseCommit(call);
      return cmdOk({ pause_ref: ref(299) });
    },
    'POST /api/workbench/v1/execution/operations/*/pause/cancel': call => {
      calls.push({ kind: 'cancel', path: call.path, body: call.body });
      if (nextCancelMode === 'unknown_503') {
        nextCancelMode = 'ok';
        return json(failure('service_unavailable', '取消暂停服务暂不可用，请重试核对。', { retryable: true }), 503);
      }
      if (nextCancelMode === 'confirmed_409') {
        nextCancelMode = 'ok';
        return json(failure('stale_write', '这道工序当前已是另一笔暂停让机记录，不能取消原来的暂停。请刷新页面后核对。'), 409);
      }
      return cmdOk({ cancelled: true });
    },
  }));
  let lastFilterProps = null, lastPagerProps = null, lastEditorProps = null, lastVoidEditorProps = null;
  let realResourceControls = null;
  const runtimeStubs = {
    'shared/runtime/react.js': { default: React, ...React },
    'shared/ui/icons.jsx': { WorkbenchIcon: () => null, TransferIcon: () => null },
    'FieldFilters.jsx': {
      default: p => { lastFilterProps = p; return React.createElement('div', { 'data-field-filters': true, 'data-disabled': p.disabled }); },
    },
    'FieldDraftModel.js': { default: { continuation: () => '' } },
    'WorkbenchCaption.jsx': { default: { useCaption() {} } },
    'WorkbenchPageContext.jsx': { default: { useSnapshot() {}, usePageLocate: () => ({ unlockSidebar() {} }) } },
    'WorkbenchControls.jsx': { default: { usePrintLayout: () => false } },
    'GanttPresentation.js': { default: { axis: () => ({ ticks: [] }), taskLines: () => ({ primary: '', secondary: '' }) } },
    'GanttPresentationUI.jsx': { default: { Axis: () => null } },
    'PointContract.js': { default: { isPoint: () => false } },
    'PointGanttModel.js': { default: { instant: v => Date.parse(v + 'Z'), bounds: (s, e) => ({ start: s, end: e }) } },
    'PointGantt.jsx': { default: { Marker: 'marker' } },
    'FieldVoidEditor.jsx': { default: p => { lastVoidEditorProps = p; return null; } },
    'FieldEditor.jsx': { default: p => { lastEditorProps = p; return null; } },
    'RunGenerationContract.js': { objectiveLabel: String },
  };
  for (const name of files) {
    if (ctx.__wbRuntime) { for (const [k, v] of Object.entries(runtimeStubs)) ctx.__wbRuntime.setStub(k, v); }
    vm.runInContext(map.get(name), ctx, { filename: name });
    if (name === 'ResourceControls.jsx') {
      realResourceControls = ctx.__wbRuntime.getModule('ResourceControls.jsx');
      const realField = realResourceControls.Field;
      const realErrorBox = realResourceControls.ErrorBox;
      const realFocusFirstInvalid = realResourceControls.focusFirstInvalid;
      runtimeStubs['ResourceControls.jsx'] = {
        Field: realField,
        ErrorBox: realErrorBox,
        focusFirstInvalid: realFocusFirstInvalid,
        EmptyState: p => React.createElement('div', { 'data-empty-state': p.title }, p.action || null),
        Pager: p => { lastPagerProps = p; return React.createElement('div', { 'data-field-pager': true, 'data-disabled': p.disabled }); },
      };
      runtimeStubs['FieldControls.jsx'] = {
        Button: p => React.createElement('button', { ...p, disabled: Boolean(p.disabled || p.reason) }, p.children),
        ErrorBox: realErrorBox,
        Feedback: () => null,
        Conflicts: () => null,
        Modal: p => React.createElement('div', { 'data-modal': p.title }, p.children, p.footer),
        Issues: () => null, State: p => React.createElement('span', {}, p.value),
      };
    }
    for (const [k, v] of Object.entries(runtimeStubs)) ctx.__wbRuntime.setStub(k, v);
  }
  const { FieldWorkspace } = ctx.__wbRuntime.getModule('FieldWorkspace.jsx');
  const WorkbenchGuards = ctx.__wbRuntime.getModule('WorkbenchGuards.js').default;
  let activeGuardPrompt = null;
  let guardPromptCount = 0;
  const unsubGuards = WorkbenchGuards.subscribe(prompt => {
    activeGuardPrompt = prompt;
    if (prompt) guardPromptCount += 1;
  });
  const resolveGuardPrompt = async (mount, leave, expectedMsg = '当前现场进度填写有未保存内容，离开或切换会丢弃这些输入。') => {
    assert(activeGuardPrompt, '预期弹出离开确认框');
    if (expectedMsg) assert(activeGuardPrompt.messages.includes(expectedMsg), '离开确认框应包含提示：' + expectedMsg);
    WorkbenchGuards.resolvePrompt(activeGuardPrompt.id, leave);
    await mount.settle();
  };
  const subNodes = root => {
    if (!root || typeof root !== 'object') return [];
    const kids = Array.isArray(root.children) ? root.children : (root.children ? [root.children] : []);
    return [root, ...kids.flatMap(subNodes)];
  };
  const alertsIn = root => subNodes(root).filter(n => n.props && n.props.role === 'alert');
  const alertsOutsideProgress = () => {
    const progressNode = mounted.nodes.find(n => n.props && n.props['data-field-progress']);
    const inside = new Set(progressNode ? subNodes(progressNode) : []);
    return mounted.nodes.filter(n => n.props && n.props.role === 'alert' && !inside.has(n));
  };

  const rowButtonsOf = (mount, targetTaskRef) => {
    const row = mount.nodes.find(n => n.type === 'tr' && n.props && n.props['data-field-task'] === targetTaskRef);
    assert(row, '未找到任务行：' + targetTaskRef);
    const buttons = subNodes(row).filter(n => n.type === 'button');
    assert.equal(buttons.length, 2, '每行任务必须包含批次号链接与右侧展开/收起两个入口按钮');
    return buttons;
  };

  // 1. Mount real FieldWorkspace + FieldDetail parent-child tree; pinned batch disables "登记暂停".
  const mounted = host.mount(FieldWorkspace, { initialContext: { plan_ref: planRef, plan_pinned: true, task_ref: taskRef }, onNavigate() {} });
  await mounted.settle();
  const pauseBtnPinned = mounted.nodes.find(n => n.props && n.props['data-field-action'] === 'pause');
  assert(pauseBtnPinned && pauseBtnPinned.props.disabled, '钉死批次禁止登记暂停');
  assert.equal(pauseBtnPinned.props.reason, '这批已钉死，请先解除钉死');

  // 2. Hand-typed invalid ETA "2026-12-06 18:" claims Field[estimated_finish_at] with 0 network requests & focuses first invalid;
  //    server 422 also claims Field[estimated_finish_at] without duplicating ErrorBox or showing top alert; editing clears it; valid ETA succeeds.
  mounted.nodes.find(n => n.props && n.props['data-field-action'] === 'finish-estimate').props.onClick();
  mounted.update();
  const callsBeforeBadEta = calls.length;
  ctx.document.activeElement = null;
  mounted.nodes.find(n => n.props && n.props['aria-label'] === '预计完工时间').props.onChange({ target: { value: '2026-12-06 18:' } });
  mounted.update();
  await mounted.nodes.find(n => n.props && n.props['data-field-eta-form']).props.onSubmit({ preventDefault() {} });
  await mounted.settle();
  assert.equal(calls.length, callsBeforeBadEta, '手填非法日期 2026-12-06 18: 必须 0 次网络请求');
  const etaFieldLocal = mounted.nodes.find(n => n.props && n.props['data-field-path'] === 'estimated_finish_at');
  assert(etaFieldLocal && text(etaFieldLocal).includes('预计完工时间'), '手填非法日期由 Field[estimated_finish_at] 就地认领');
  assert.equal(mounted.nodes.find(n => n.props && n.props['aria-label'] === '预计完工时间').props['aria-invalid'], true, '非法日期输入框标 aria-invalid');
  assert.equal(alertsIn(mounted.nodes.find(n => n.props && n.props['data-field-eta-form'])).length, 0, '已被 Field 认领的字段错误不在表单 ErrorBox 重复');
  assert.equal(alertsOutsideProgress().length, 0, '手填非法日期绝不在工作区顶部展示错误框');
  assert.equal(ctx.document.activeElement && ctx.document.activeElement.getAttribute('aria-label'), '预计完工时间', '手填非法日期将焦点真实落到首个无效字段');

  // Server 422 on finish_estimate claims Field[estimated_finish_at] and focuses first invalid.
  mounted.nodes.find(n => n.props && n.props['aria-label'] === '预计完工时间').props.onChange({ target: { value: '2026-12-05 18:30:00' } });
  mounted.update();
  assert(!text(mounted.nodes.find(n => n.props && n.props['data-field-path'] === 'estimated_finish_at')).includes('请填写有效的预计完工时间'), '修改预计完工字段立即清本地错误');
  nextEtaMode = 'field_422';
  ctx.document.activeElement = null;
  await mounted.nodes.find(n => n.props && n.props['data-field-eta-form']).props.onSubmit({ preventDefault() {} });
  await mounted.settle();
  const etaField422 = mounted.nodes.find(n => n.props && n.props['data-field-path'] === 'estimated_finish_at');
  assert(etaField422 && text(etaField422).includes('预计完工时刻必须晚于当前时间。'), 'P5: finish_estimate 422 由 Field[estimated_finish_at] 原位认领');
  assert.equal(mounted.nodes.find(n => n.props && n.props['aria-label'] === '预计完工时间').props['aria-invalid'], true, 'P5: 422 预计完工输入框标 aria-invalid');
  assert.equal(alertsIn(mounted.nodes.find(n => n.props && n.props['data-field-eta-form'])).length, 0, 'P5: 排除字段路径后表单 ErrorBox 不重复渲染已认领 422');
  assert.equal(alertsOutsideProgress().length, 0, 'P5: finish_estimate 422 不在 FieldWorkspace 顶部展示无差别错误框');
  assert.equal(ctx.document.activeElement && ctx.document.activeElement.getAttribute('aria-label'), '预计完工时间', 'P5: finish_estimate 422 将焦点真实落到首个无效字段');

  // Editing ETA field clears current finish_estimate rejection, then valid ETA succeeds.
  mounted.nodes.find(n => n.props && n.props['aria-label'] === '预计完工时间').props.onChange({ target: { value: '2026-12-05 19:00:00' } });
  mounted.update();
  assert(!text(mounted.nodes.find(n => n.props && n.props['data-field-path'] === 'estimated_finish_at')).includes('预计完工时刻必须晚于当前时间。'), 'P5: 修改字段清除当前动作 422 错误');
  await mounted.nodes.find(n => n.props && n.props['data-field-eta-form']).props.onSubmit({ preventDefault() {} });
  await mounted.settle();
  const etaCall = calls.filter(c => c.kind === 'eta').at(-1);
  assert.equal(etaCall.body.input.estimated_finish_at, '2026-12-05T19:00:00');
  assert.equal(etaCall.body.input.declared_operator, '王班长');
  const etaKey = etaCall.body.request_key;

  // 3. Unpinned batch: 503 unknown error locks whole FieldWorkspace (rows/collapse, filters, pager, files, closed-out jump, sibling detail buttons), keeps dirty guard active even if FieldDetail unmounts, and replays with frozen key & payload.
  currentTask = { ...currentTask, batch_pinned: false };
  mounted.nodes.find(n => n.props && n.props['aria-label'] === '刷新现场记录').props.onClick();
  await mounted.settle();
  const pauseBtnOpen = mounted.nodes.find(n => n.props && n.props['data-field-action'] === 'pause');
  assert(!pauseBtnOpen.props.disabled, '未钉死批次允许登记暂停');
  pauseBtnOpen.props.onClick();
  mounted.update();
  mounted.nodes.find(n => n.props && n.props['aria-label'] === '暂停原因').props.onChange({ target: { value: '等夹具' } });
  mounted.update();
  nextPauseMode = 'unknown_503';
  const listReadsBeforeUnknown = listReadCount;
  pauseGate = deferred();
  const inFlightPause = mounted.nodes.find(n => n.props && n.props['data-field-pause-form']).props.onSubmit({ preventDefault() {} });
  mounted.update();
  for (const btn of rowButtonsOf(mounted, taskRef)) {
    assert.equal(btn.props.disabled, true, 'P5/A1: 首发在途（progressBusy=true）必须锁住当前行收起按钮');
  }
  for (const btn of rowButtonsOf(mounted, otherTaskRef)) {
    assert.equal(btn.props.disabled, true, 'P5/A1: 首发在途必须锁住异行切换按钮');
  }
  pauseGate.resolve();
  await inFlightPause;
  await mounted.settle();
  const firstPauseCall = calls.filter(c => c.kind === 'pause').at(-1);
  assert.notEqual(firstPauseCall.body.request_key, etaKey, '不同命令必须生成可区分的新 request_key');
  assert.equal(listReadCount, listReadsBeforeUnknown, '结果未知时不刷新不标成功');
  assert.equal(WorkbenchGuards.hasDirty(), true, '未决期间父层 FieldWorkspace 离开守卫保持激活');
  assert(mounted.nodes.some(n => n.props && n.props['data-field-progress-pending']), '结果未知时父层顶部展示未决重放入口');
  // 全页互斥矩阵断言：未决且请求结束后，当前行两个入口按钮均允许只读收起，异行按钮与筛选/翻页/报工文件/刷新/已结案跳转/详情兄弟按钮继续锁定。
  for (const btn of rowButtonsOf(mounted, taskRef)) {
    assert.equal(btn.props.disabled, false, 'P5/A1: 未决且请求已结束时，当前已展开行的两个入口按钮均允许点击收起');
  }
  for (const btn of rowButtonsOf(mounted, otherTaskRef)) {
    assert.equal(btn.props.disabled, true, 'P5/A1: 未决期间异行任务的两个按钮仍被锁定');
  }
  assert(mounted.nodes.some(n => n.props && n.props.className === 'field-detail'), '未决期间 FieldDetail 默认保持挂载');
  assert.equal(lastFilterProps.disabled, true, '未决期间锁住 FieldFilters');
  assert.equal(lastPagerProps.disabled, true, '未决期间锁住 Pager');
  assert.equal(mounted.nodes.find(n => n.props && n.props['aria-label'] === '刷新现场记录').props.disabled, true, '未决期间锁住刷新按钮');
  assert.equal(mounted.nodes.find(n => n.type === 'button' && text(n).trim() === '报工文件').props.disabled, true, '未决期间锁住顶部报工文件按钮');
  assert.equal(mounted.nodes.find(n => n.type === 'button' && text(n).replace(/\s+/g, '') === '查看最后排程v2').props.disabled, true, '未决期间锁住已结案跳转按钮');
  assert.equal(mounted.nodes.find(n => n.type === 'button' && text(n).trim() === '新增本次报工').props.disabled, true, '未决期间锁住新增本次报工');
  assert.equal(mounted.nodes.find(n => n.type === 'button' && text(n).trim() === '现场实际甘特').props.disabled, true, '未决期间锁住现场实际甘特');
  for (const label of ['补齐 R-001', '更正 R-001', '撤销 R-001']) {
    assert.equal(mounted.nodes.find(n => n.type === 'button' && n.props['aria-label'] === label).props.disabled, true, '未决期间锁住逐次报工操作：' + label);
  }
  await mounted.settle();
  assert.equal(listReadCount, listReadsBeforeUnknown, '未决期间列表发出 0 次额外读取请求');

  // Replay succeeds using exact frozen request_key and payload, refreshes list, and clears dirty guard.
  const replayBtn = mounted.nodes.find(n => n.props && n.props['data-field-action'] === 'progress-replay');
  assert(replayBtn && !replayBtn.props.disabled, '父层顶部重试核对上次结果可点击');
  await replayBtn.props.onClick();
  await mounted.settle();
  const replayCall = calls.filter(c => c.kind === 'pause').at(-1);
  assert.equal(replayCall.body.request_key, firstPauseCall.body.request_key, '丢回执重放必须复用冻结的原 request_key');
  assert.deepEqual(replayCall.body.input, firstPauseCall.body.input, '丢回执重放必须发送冻结的原载荷');
  assert(listReadCount > listReadsBeforeUnknown, '重放拿到确定回执后再刷新');
  assert.equal(WorkbenchGuards.hasDirty(), false, '重放确认成功后释放离开守卫');
  assert(!mounted.nodes.some(n => n.props && n.props['data-field-progress-pending']), '重放成功后关闭父层未决提示条');

  // 3a. Second 503 unconfirmed: even if detail disappears (external state / list becomes empty), FieldWorkspace top keeps pending banner + dirty guard + disabled retry, and abandon resets cleanly.
  mounted.nodes.find(n => n.props && n.props['data-field-action'] === 'pause').props.onClick();
  mounted.update();
  mounted.nodes.find(n => n.props && n.props['aria-label'] === '暂停原因').props.onChange({ target: { value: '换刀等待' } });
  mounted.update();
  nextPauseMode = 'unknown_503';
  await mounted.nodes.find(n => n.props && n.props['data-field-pause-form']).props.onSubmit({ preventDefault() {} });
  await mounted.settle();
  assert.equal(WorkbenchGuards.hasDirty(), true);
  // Check FieldTable empty-state retry button is disabled when disabled=true (progressLocked).
  const { FieldTable } = ctx.__wbRuntime.getModule('FieldTable.jsx');
  const emptyErrTable = host.mount(FieldTable, {
    tasks: [], loading: false, loaded: false, filtered: false, onClear() {}, error: new Error('列表失败'),
    onRetry() { throw new Error('Must not retry while locked'); }, opened: null, onOpen() {}, disabled: true, canCollapseOpened: false,
  });
  const emptyRetryBtn = emptyErrTable.nodes.find(n => n.type === 'button' && text(n).trim() === '刷新现场任务');
  assert(emptyRetryBtn && emptyRetryBtn.props.disabled === true, '空表错误重试按钮在 progressLocked 时禁用');
  emptyErrTable.unmount();
  const abandonBtn = mounted.nodes.find(n => n.props && n.props['data-field-action'] === 'progress-abandon');
  assert(abandonBtn && !abandonBtn.props.disabled, '放弃本次重试在未决态始终可点');
  abandonBtn.props.onClick();
  await mounted.settle();
  assert.equal(WorkbenchGuards.hasDirty(), false, '放弃本次重试后干净复位离开守卫');
  assert(!mounted.nodes.some(n => n.props && n.props['data-field-progress-pending']), '放弃本次重试后关闭未决提示条');

  // 3b. Confirmed 422 & 409 rejection: inline inside pause form (zero top alerts), opening another form clears rejection, and next submit uses a fresh distinct request_key.
  mounted.nodes.find(n => n.props && n.props['data-field-action'] === 'pause').props.onClick();
  mounted.update();
  mounted.nodes.find(n => n.props && n.props['aria-label'] === '暂停原因').props.onChange({ target: { value: '换刀' } });
  mounted.update();
  nextPauseMode = 'field_422';
  ctx.document.activeElement = null;
  await mounted.nodes.find(n => n.props && n.props['data-field-pause-form']).props.onSubmit({ preventDefault() {} });
  await mounted.settle();
  const reasonField422 = mounted.nodes.find(n => n.props && n.props['data-field-path'] === 'reason');
  assert(reasonField422 && text(reasonField422).includes('请填写有效的暂停原因。'), 'P5: register_pause 422 由 Field[reason] 原位认领');
  assert.equal(alertsOutsideProgress().length, 0, 'P5: register_pause 422 不在顶部展示错误框');
  assert.equal(ctx.document.activeElement && ctx.document.activeElement.getAttribute('aria-label'), '暂停原因', 'P5: register_pause 422 将焦点真实落到首个无效字段');
  mounted.nodes.find(n => n.props && n.props['aria-label'] === '暂停原因').props.onChange({ target: { value: '换刀调整' } });
  mounted.update();
  assert(!text(mounted.nodes.find(n => n.props && n.props['data-field-path'] === 'reason')).includes('请填写有效的暂停原因。'), 'P5: 修改暂停原因清当前 register_pause 错误');

  nextPauseMode = 'confirmed_409';
  await mounted.nodes.find(n => n.props && n.props['data-field-pause-form']).props.onSubmit({ preventDefault() {} });
  await mounted.settle();
  const rejectedKey = calls.filter(c => c.kind === 'pause').at(-1).body.request_key;
  assert(!mounted.nodes.some(n => n.props && n.props['data-field-progress-pending']), '明确 409 未提交不留在未决重放态');
  const pauseForm409 = mounted.nodes.find(n => n.props && n.props['data-field-pause-form']);
  assert(alertsIn(pauseForm409).some(n => text(n).includes('已处于暂停状态。')), 'P5: register_pause 409 原位展示在 pause 表单内');
  assert.equal(alertsOutsideProgress().length, 0, 'P5: register_pause 409 不在顶部工作区展示无差别错误框');
  // Opening another form from dirty pause form confirms leave first and symmetrically withdraws prior action rejection.
  const switchToEtaPromise = mounted.nodes.find(n => n.props && n.props['data-field-action'] === 'finish-estimate').props.onClick();
  await resolveGuardPrompt(mounted, true);
  await switchToEtaPromise;
  await mounted.settle();
  // Clean ETA form switches directly back to pause without prompting.
  const promptsBeforeCleanSwitch = guardPromptCount;
  mounted.nodes.find(n => n.props && n.props['data-field-action'] === 'pause').props.onClick();
  mounted.update();
  assert.equal(guardPromptCount, promptsBeforeCleanSwitch, '未修改的 ETA 表单切回暂停无需离开确认');
  assert.equal(alertsIn(mounted.nodes.find(n => n.props && n.props['data-field-pause-form'])).length, 0, 'P5: 开另一表单对称撤下旧动作确认拒绝');
  mounted.nodes.find(n => n.props && n.props['aria-label'] === '暂停原因').props.onChange({ target: { value: '换刀' } });
  mounted.update();
  await mounted.nodes.find(n => n.props && n.props['data-field-pause-form']).props.onSubmit({ preventDefault() {} });
  await mounted.settle();
  assert.notEqual(calls.filter(c => c.kind === 'pause').at(-1).body.request_key, rejectedKey, '明确终拒后再次提交应获取新 request_key');

  // 3c. Replay receiving confirmed 409 while action form is still mounted claims error inline (no top replay-rejected box).
  mounted.nodes.find(n => n.props && n.props['data-field-action'] === 'pause').props.onClick();
  mounted.update();
  mounted.nodes.find(n => n.props && n.props['aria-label'] === '暂停原因').props.onChange({ target: { value: '重放原位归属' } });
  mounted.update();
  nextPauseMode = 'unknown_503';
  await mounted.nodes.find(n => n.props && n.props['data-field-pause-form']).props.onSubmit({ preventDefault() {} });
  await mounted.settle();
  assert(mounted.nodes.some(n => n.props && n.props['data-field-progress-pending']), '前置：进入未决重放态');
  nextPauseMode = 'confirmed_409';
  await mounted.nodes.find(n => n.props && n.props['data-field-action'] === 'progress-replay').props.onClick();
  await mounted.settle();
  assert(!mounted.nodes.some(n => n.props && n.props['data-field-progress-pending']), '重放明确拒绝后退出未决态');
  assert(!mounted.nodes.some(n => n.props && n.props['data-field-progress-replay-rejected']), 'P5: 原表单仍在时重放明确拒绝原位归属，工作区不重复展示终态框');
  assert(alertsIn(mounted.nodes.find(n => n.props && n.props['data-field-pause-form'])).some(n => text(n).includes('已处于暂停状态。')), 'P5: 重放 409 归属回原 pause 表单');
  assert.equal(alertsOutsideProgress().length, 0, 'P5: 重放 409 原位归属时顶部零错误框');
  const refreshAfterReplay409 = mounted.nodes.find(n => n.props && n.props['aria-label'] === '刷新现场记录').props.onClick();
  await resolveGuardPrompt(mounted, true);
  await refreshAfterReplay409;
  await mounted.settle();

  // 4. Open pause shows status, disables "填预计完工"; cancel_pause 409 shows inline beside cancel button;
  //    starting report editor / switching task / returnToCurrentOfficial / refresh symmetrically withdraw it;
  //    replay after detail/button unmounts falls back to one-shot workspace session verdict; valid cancel_pause sends exact pause_ref.
  currentTask = {
    ...currentTask,
    execution: { ...partialExecution, open_pause: { pause_ref: ref(299), paused_at: '2026-12-05T09:30:00', reason: '等夹具' } },
  };
  mounted.nodes.find(n => n.props && n.props['aria-label'] === '刷新现场记录').props.onClick();
  await mounted.settle();
  assert(text(mounted.tree).includes('暂停让机中'), '展示暂停让机中状态');
  assert(mounted.nodes.find(n => n.props && n.props['data-field-action'] === 'finish-estimate').props.disabled, '暂停时禁用填预计完工');

  const triggerCancel409 = async () => {
    nextCancelMode = 'confirmed_409';
    await mounted.nodes.find(n => n.props && n.props['data-field-action'] === 'cancel-pause').props.onClick();
    await mounted.settle();
    const cancelErr = mounted.nodes.find(n => n.props && n.props['data-field-cancel-pause-error']);
    assert(cancelErr && text(cancelErr).includes('另一笔暂停让机记录'), 'P5: cancel_pause 409 紧贴取消暂停按钮原位展示');
    assert.equal(alertsOutsideProgress().length, 0, 'P5: cancel_pause 409 不在工作区顶部展示');
  };
  // (a) Starting report editor withdraws cancel_pause rejection.
  await triggerCancel409();
  mounted.nodes.find(n => n.type === 'button' && text(n).trim() === '新增本次报工').props.onClick();
  mounted.update();
  assert(!mounted.nodes.some(n => n.props && n.props['data-field-cancel-pause-error']), 'P5: 开始报工编辑对称撤下旧动作确认拒绝');
  await lastEditorProps.onClose();
  await mounted.settle();
  // (b) Switching/closing task withdraws cancel_pause rejection.
  await triggerCancel409();
  await mounted.nodes.find(n => n.type === 'button' && n.props.className === 'field-link').props.onClick();
  await mounted.settle();
  await mounted.nodes.find(n => n.type === 'button' && n.props.className === 'field-link').props.onClick();
  await mounted.settle();
  assert(!mounted.nodes.some(n => n.props && n.props['data-field-cancel-pause-error']), 'P5: 切工序对称撤下旧动作确认拒绝');
  // (c) returnToCurrentOfficial withdraws cancel_pause rejection.
  await triggerCancel409();
  mounted.nodes.find(n => n.props && n.props['data-field-action'] === 'follow-latest').props.onClick();
  await mounted.settle();
  assert(!mounted.nodes.some(n => n.props && n.props['data-field-cancel-pause-error']), 'P5: returnToCurrentOfficial 对称撤下旧动作确认拒绝');
  // (d) Manual refresh withdraws cancel_pause rejection.
  await triggerCancel409();
  mounted.nodes.find(n => n.props && n.props['aria-label'] === '刷新现场记录').props.onClick();
  await mounted.settle();
  assert(!mounted.nodes.some(n => n.props && n.props['data-field-cancel-pause-error']), 'P5: 手动刷新对称撤下旧动作确认拒绝');
  await mounted.nodes.find(n => n.props && n.props['data-field-action'] === 'cancel-pause').props.onClick();
  await mounted.settle();
  assert.equal(calls.filter(c => c.kind === 'cancel').at(-1).body.input.pause_ref, ref(299), '取消暂停必须传页面看到的 pause_ref');

  // 4b. unreported + open_pause still exposes "取消暂停" while keeping ETA & pause hidden.
  currentTask = {
    ...currentTask,
    execution: {
      ...partialExecution,
      execution_state: 'unreported', data_quality: 'incomplete',
      known_completed_quantity: 0, remaining_quantity: 10, unknown_record_count: 0,
      reports: [],
      open_pause: { pause_ref: ref(300), paused_at: '2026-12-05T09:40:00', reason: '撤销报工后残留暂停' },
    },
  };
  mounted.nodes.find(n => n.props && n.props['aria-label'] === '刷新现场记录').props.onClick();
  await mounted.settle();
  assert(!mounted.nodes.some(n => n.props && n.props['data-field-action'] === 'finish-estimate'), 'unreported 态不展示填预计完工');
  assert(!mounted.nodes.some(n => n.props && n.props['data-field-action'] === 'pause'), 'unreported 态不展示登记暂停');
  const unreportedCancelBtn = mounted.nodes.find(n => n.props && n.props['data-field-action'] === 'cancel-pause');
  assert(unreportedCancelBtn && !unreportedCancelBtn.props.disabled, 'unreported + open_pause 必须保留取消暂停出口');
  await unreportedCancelBtn.props.onClick();
  await mounted.settle();
  assert.deepEqual(calls.filter(c => c.kind === 'cancel').at(-1).body.input, { pause_ref: ref(300) }, 'unreported + open_pause 取消暂停传准确 pause_ref');

  // 4c. Orthogonal command outcome x readState matrix on real FieldWorkspace:
  // reportSaved + 503 retains "本次报工已保存" and grants across retry;
  // reportSaved(with grants) -> pause 503 -> abandon -> reload 503 shows abandon+refresh failure, never "报工已保存", never stale grants;
  // reportSaved(with grants) -> pause committed -> reload 503 shows pause+refresh failure, never stale grants; paging/filter clears notice.
  currentTask = { ...currentTask, execution: { ...partialExecution } };
  mounted.nodes.find(n => n.props && n.props['aria-label'] === '刷新现场记录').props.onClick();
  await mounted.settle();
  const saveStatusText = () => {
    const node = mounted.nodes.find(n => n.props && String(n.props.className || '').includes('field-save-status'));
    return node ? text(node).trim() : '';
  };
  const submitReportWithGrant = async (failReload) => {
    nextReportGrants = [{ operator_id: 'O1', machine_id: 'M1' }];
    mounted.nodes.find(n => n.type === 'button' && text(n).trim() === '新增本次报工').props.onClick();
    mounted.update();
    // 确收后由 FieldWorkspace 自动收起编辑器并按回执重读列表，没有单独的“刷新已确认结果”一步：重读成败开关要在提交前就位。
    failListRead = failReload;
    await lastEditorProps.command.submit('execution', 'create', taskRef, lastEditorProps.basis.current.data.task.execution.write_context, { completed_quantity: 1, declared_operator: '王班长', grant_machine_permission: true });
    await mounted.settle();
  };

  // (i) reportSaved + auto-reload 503 -> keeps reportSaved & grants; retry remembers reportSaved & grants.
  await submitReportWithGrant(true);
  assert.equal(saveStatusText(), '本次报工已保存，现场记录刷新失败。请刷新现场记录。', '报工确收后重读 503 保留本次报工已保存并提示刷新失败');
  assert(text(mounted.tree).includes('O1 可操作 M1'), '报工确收后重读 503 仍保留本次回执附带的设备授权');
  failListRead = false;
  mounted.nodes.find(n => n.props && n.props['aria-label'] === '刷新现场记录').props.onClick();
  await mounted.settle();
  assert.equal(saveStatusText(), '已保存并刷新最新报工。', '失败后点击重读仍记得上次确收的是 reportSaved');
  assert(text(mounted.tree).includes('O1 可操作 M1'), '重读成功后本次报工回执附带的设备授权继续可见');

  // (ii) With prior reportSaved grants visible -> pause 503 -> abandon -> auto-reload 503.
  mounted.nodes.find(n => n.props && n.props['data-field-action'] === 'pause').props.onClick();
  mounted.update();
  mounted.nodes.find(n => n.props && n.props['aria-label'] === '暂停原因').props.onChange({ target: { value: '换急单' } });
  mounted.update();
  nextPauseMode = 'unknown_503';
  await mounted.nodes.find(n => n.props && n.props['data-field-pause-form']).props.onSubmit({ preventDefault() {} });
  await mounted.settle();
  failListRead = true;
  mounted.nodes.find(n => n.props && n.props['data-field-action'] === 'progress-abandon').props.onClick();
  await mounted.settle();
  assert.equal(saveStatusText(), '已放弃上次未确认提交的重试，现场记录刷新失败。请刷新现场记录。', '放弃重试后自动重读 503 必须显示放弃重试+刷新失败');
  assert(!text(mounted.tree).includes('报工已保存'), '放弃重试后重读 503 绝不能误报报工已保存');
  assert(!text(mounted.tree).includes('O1 可操作 M1'), '放弃重试后旧报工 grants 必须清零不再渲染');
  failListRead = false;
  mounted.nodes.find(n => n.type === 'button' && text(n).trim() === '刷新现场任务').props.onClick();
  await mounted.settle();
  assert.equal(saveStatusText(), '已放弃上次未确认提交的重试，已刷新最新现场记录。', '放弃重试重读恢复后显示已刷新最新现场记录');
  assert(!text(mounted.tree).includes('O1 可操作 M1'), '放弃重试重读恢复后旧报工 grants 仍不出现');

  // (iii) With prior reportSaved grants visible -> pause commits -> auto-reload 503 drops stale grants.
  await submitReportWithGrant(false);
  assert(text(mounted.tree).includes('O1 可操作 M1'), '前置条件：本次报工授权可见');
  mounted.nodes.find(n => n.props && n.props['data-field-action'] === 'pause').props.onClick();
  mounted.update();
  mounted.nodes.find(n => n.props && n.props['aria-label'] === '暂停原因').props.onChange({ target: { value: '等料' } });
  mounted.update();
  nextPauseMode = 'ok';
  failListRead = true;
  await mounted.nodes.find(n => n.props && n.props['data-field-pause-form']).props.onSubmit({ preventDefault() {} });
  await mounted.settle();
  assert.equal(saveStatusText(), '已登记暂停让机，现场记录刷新失败。请刷新现场记录。', '进度确收后重读 503 显示该进度命令自己的结果与刷新失败');
  assert(!text(mounted.tree).includes('报工已保存') && !text(mounted.tree).includes('O1 可操作 M1'), '进度确收后重读 503 不误报报工已保存、不带旧 grants');
  failListRead = false;
  mounted.nodes.find(n => n.type === 'button' && text(n).trim() === '刷新现场任务').props.onClick();
  await mounted.settle();
  assert.equal(saveStatusText(), '已登记暂停让机，已刷新现场记录。', '进度确收重读恢复后显示该进度已刷新');
  assert(!text(mounted.tree).includes('O1 可操作 M1'), '进度确收重读恢复后旧 grants 不再出现');

  // (iv) User paging clears previous outcome banner.
  lastPagerProps.onPage(2);
  await mounted.settle();
  assert.equal(saveStatusText(), '', '用户主动翻页清空上次命令结果提示');
  mounted.nodes.find(n => n.type === 'button' && n.props.className === 'field-link').props.onClick();
  await mounted.settle();

  // (v) A11: Prior reportSaved with grants -> next report create gets 503 unconfirmed -> clears prior saved notice & stale grants.
  await submitReportWithGrant(false);
  assert.equal(saveStatusText(), '已保存并刷新最新报工。');
  assert(text(mounted.tree).includes('O1 可操作 M1'));
  mounted.nodes.find(n => n.type === 'button' && text(n).trim() === '新增本次报工').props.onClick();
  mounted.update();
  assert.equal(saveStatusText(), '已保存并刷新最新报工。', '仅打开编辑器尚未发出新命令时保留上笔提示');
  assert(text(mounted.tree).includes('O1 可操作 M1'), '仅打开编辑器时保留上笔授权');
  nextReportCreateMode = 'unknown_503';
  await lastEditorProps.command.submit('execution', 'create', taskRef, lastEditorProps.basis.current.data.task.execution.write_context, { completed_quantity: 1, declared_operator: '王班长' });
  await mounted.settle();
  assert.equal(lastEditorProps.command.unconfirmed, true, '新报工收到 503 进入 unconfirmed');
  assert.equal(saveStatusText(), '', 'A11: 新报工 503 未决后页面无上一笔已保存提示');
  assert(!text(mounted.tree).includes('已保存') && !text(mounted.tree).includes('O1 可操作 M1'), 'A11: 新报工 503 未决后页面无旧已保存文案与旧 grants');
  await lastEditorProps.command.replay();
  await mounted.settle();
  assert.equal(saveStatusText(), '已保存并刷新最新报工。', 'A11: 重放确收后 FieldWorkspace 自动收口并按回执重读');

  // (vi) A11: Report void commits (state='voided') -> auto-reload 503 -> displays voided+refresh failure (never "报工已保存"), retry still belongs to void.
  await submitReportWithGrant(false);
  assert(text(mounted.tree).includes('O1 可操作 M1'));
  mounted.nodes.find(n => n.type === 'button' && n.props['aria-label'] === '撤销 R-001').props.onClick();
  mounted.update();
  // 撤销确收同样由 FieldWorkspace 自动收口重读：回读失败开关在提交前就位。
  failListRead = true;
  await lastVoidEditorProps.command.submit('execution', 'report_void', sampleReport.report_ref, sampleReport.write_context, { reason: '录错数量', declared_operator: '王班长' });
  await mounted.settle();
  assert.equal(saveStatusText(), '已撤销报工，现场记录刷新失败。请刷新现场记录。', 'A11: 报工撤销确收后回读 503 必须显示已撤销报工+刷新失败');
  assert(!text(mounted.tree).includes('报工已保存') && !text(mounted.tree).includes('O1 可操作 M1'), 'A11: 撤销回读 503 绝不误显报工已保存或残留旧 grants');
  failListRead = false;
  mounted.nodes.find(n => n.props && n.props['aria-label'] === '刷新现场记录').props.onClick();
  await mounted.settle();
  assert.equal(saveStatusText(), '已撤销报工，已刷新现场记录。', 'A11: 撤销回读失败后刷新重试仍归属该笔撤销');
  assert(!text(mounted.tree).includes('报工已保存') && !text(mounted.tree).includes('O1 可操作 M1'), 'A11: 撤销重试成功后无旧报工文案与旧 grants');

  // (vii) A11 + P5: Register pause rejected by 409 -> shown inline in form (not top), paging or changing filter immediately clears it.
  const triggerPause409 = async () => {
    mounted.nodes.find(n => n.props && n.props['data-field-action'] === 'pause').props.onClick();
    mounted.update();
    mounted.nodes.find(n => n.props && n.props['aria-label'] === '暂停原因').props.onChange({ target: { value: '等检具' } });
    mounted.update();
    nextPauseMode = 'confirmed_409';
    await mounted.nodes.find(n => n.props && n.props['data-field-pause-form']).props.onSubmit({ preventDefault() {} });
    await mounted.settle();
    assert(alertsIn(mounted.nodes.find(n => n.props && n.props['data-field-pause-form'])).some(n => text(n).includes('已处于暂停状态。')), '前置：暂停 409 错误已原位展示在表单内');
    assert.equal(alertsOutsideProgress().length, 0, 'P5: 暂停 409 不在顶部展示');
  };
  await triggerPause409();
  const pageAfter409 = lastPagerProps.onPage(2);
  await resolveGuardPrompt(mounted, true);
  await pageAfter409;
  await mounted.settle();
  assert(!mounted.nodes.some(n => n.props && n.props.role === 'alert' && text(n).includes('已处于暂停状态。')), 'A11: 暂停 409 拒绝后翻页立即清除旧 progressError');
  mounted.nodes.find(n => n.type === 'button' && n.props.className === 'field-link').props.onClick();
  await mounted.settle();
  await triggerPause409();
  const filterAfter409 = lastFilterProps.onChange({ plan_ref: planRef, state: 'started' });
  await resolveGuardPrompt(mounted, true);
  await filterAfter409;
  await mounted.settle();
  assert(!mounted.nodes.some(n => n.props && n.props.role === 'alert' && text(n).includes('已处于暂停状态。')), 'A11: 暂停 409 拒绝后切换筛选立即清除旧 progressError');
  lastFilterProps.onChange({ plan_ref: planRef, state: 'all' });
  await mounted.settle();
  // Re-open task before R2-A3 & step 5.
  mounted.nodes.find(n => n.type === 'button' && n.props.className === 'field-link').props.onClick();
  await mounted.settle();

  // 4d. R2-A3: Progress draft dirty guard orthogonal matrix (clean / revert-to-initial / Cancel bypasses confirm; dirty blocks & retains state on cancel across collapse/switch/refresh/filter/page/switchVersion/follow-latest/report-editor/files/mode-swap, clears & proceeds on confirm).
  {
    const promptsStart = guardPromptCount;
    // Clean form: open ETA without edit -> collapse directly, no prompt.
    mounted.nodes.find(n => n.props && n.props['data-field-action'] === 'finish-estimate').props.onClick();
    await mounted.settle();
    assert.equal(WorkbenchGuards.hasDirty(), false, 'R2-A3: 刚打开未修改的 ETA 表单不触发脏守卫');
    await rowButtonsOf(mounted, taskRef)[1].props.onClick();
    await mounted.settle();
    assert.equal(guardPromptCount, promptsStart, 'R2-A3: 未修改表单收起当前行不弹确认');
    assert(!mounted.nodes.some(n => n.props && n.props.className === 'field-detail'), 'R2-A3: 未修改表单直接收起');

    // Re-open task, edit ETA then revert to initial -> auto-clean, no prompt.
    await rowButtonsOf(mounted, taskRef)[0].props.onClick();
    await mounted.settle();
    mounted.nodes.find(n => n.props && n.props['data-field-action'] === 'finish-estimate').props.onClick();
    await mounted.settle();
    mounted.nodes.find(n => n.props && n.props['aria-label'] === '预计完工时间').props.onChange({ target: { value: '2026-12-06 18:' } });
    await mounted.settle();
    assert.equal(WorkbenchGuards.hasDirty(), true, 'R2-A3: 填写 ETA 后激活离开守卫');
    mounted.nodes.find(n => n.props && n.props['aria-label'] === '预计完工时间').props.onChange({ target: { value: '' } });
    await mounted.settle();
    assert.equal(WorkbenchGuards.hasDirty(), false, 'R2-A3: 改回初值自动恢复干净');
    await rowButtonsOf(mounted, taskRef)[0].props.onClick();
    await mounted.settle();
    assert.equal(guardPromptCount, promptsStart, 'R2-A3: 改回初值后收起无需确认');

    // Re-open task, open pause form, enter text, click form Cancel -> clears directly without confirm.
    await rowButtonsOf(mounted, taskRef)[0].props.onClick();
    await mounted.settle();
    mounted.nodes.find(n => n.props && n.props['data-field-action'] === 'pause').props.onClick();
    await mounted.settle();
    mounted.nodes.find(n => n.props && n.props['aria-label'] === '暂停原因').props.onChange({ target: { value: '临时等检具' } });
    await mounted.settle();
    assert.equal(WorkbenchGuards.hasDirty(), true, 'R2-A3: 填写暂停原因后激活离开守卫');
    const pauseCancelBtn = subNodes(mounted.nodes.find(n => n.props && n.props['data-field-pause-form'])).find(n => n.type === 'button' && text(n).trim() === '取消');
    pauseCancelBtn.props.onClick();
    await mounted.settle();
    assert.equal(guardPromptCount, promptsStart, 'R2-A3: 表单自带取消按钮直接清空草稿不弹确认');
    assert(!mounted.nodes.some(n => n.props && n.props['data-field-pause-form']), 'R2-A3: 点取消后关闭暂停表单');
    assert.equal(WorkbenchGuards.hasDirty(), false, 'R2-A3: 点取消后释放离开守卫');

    // Dirty ETA draft with local validation error: cancelling confirmLeave retains input, error, opened row & page with 0 network requests.
    mounted.nodes.find(n => n.props && n.props['data-field-action'] === 'finish-estimate').props.onClick();
    await mounted.settle();
    mounted.nodes.find(n => n.props && n.props['aria-label'] === '预计完工时间').props.onChange({ target: { value: '2026-12-06 18:' } });
    await mounted.settle();
    await mounted.nodes.find(n => n.props && n.props['data-field-eta-form']).props.onSubmit({ preventDefault() {} });
    await mounted.settle();
    const assertEtaDraftPreserved = (callsSnapshot, label) => {
      assert.equal(calls.length, callsSnapshot, 'R2-A3(' + label + '): 取消确认时 0 网络请求');
      const etaInput = mounted.nodes.find(n => n.props && n.props['aria-label'] === '预计完工时间');
      assert(etaInput && etaInput.props.value === '2026-12-06 18:', 'R2-A3(' + label + '): 取消确认保留输入');
      const etaField = mounted.nodes.find(n => n.props && n.props['data-field-path'] === 'estimated_finish_at');
      assert(etaField && text(etaField).includes('请填写有效的预计完工时间'), 'R2-A3(' + label + '): 取消确认保留表单错误提示');
      assert.equal(rowButtonsOf(mounted, taskRef)[1].props['aria-expanded'], true, 'R2-A3(' + label + '): 取消确认保留当前展开行');
      assert.equal(lastPagerProps.page.number, 1, 'R2-A3(' + label + '): 取消确认保留当前页码');
      assert.equal(WorkbenchGuards.hasDirty(), true, 'R2-A3(' + label + '): 取消确认继续保持脏守卫');
    };
    const cancelCases = [
      ['收起当前行', () => rowButtonsOf(mounted, taskRef)[1].props.onClick()],
      ['切换异行', () => rowButtonsOf(mounted, otherTaskRef)[0].props.onClick()],
      ['刷新现场记录', () => mounted.nodes.find(n => n.props && n.props['aria-label'] === '刷新现场记录').props.onClick()],
      ['翻页', () => lastPagerProps.onPage(2)],
      ['切换筛选', () => lastFilterProps.onChange({ plan_ref: planRef, state: 'started' })],
      ['切历史版', () => mounted.nodes.find(n => n.type === 'button' && text(n).replace(/\s+/g, '') === '查看最后排程v2').props.onClick()],
      ['开普通报工编辑', () => mounted.nodes.find(n => n.type === 'button' && text(n).trim() === '新增本次报工').props.onClick()],
      ['开报工文件', () => mounted.nodes.find(n => n.type === 'button' && text(n).trim() === '报工文件').props.onClick()],
      ['同任务互换暂停表单', () => mounted.nodes.find(n => n.props && n.props['data-field-action'] === 'pause').props.onClick()],
    ];
    for (const [label, trigger] of cancelCases) {
      const snap = calls.length;
      const pending = trigger();
      await resolveGuardPrompt(mounted, false);
      await pending;
      assertEtaDraftPreserved(snap, label);
    }

    // Confirming mode swap clears ETA draft and opens clean pause form.
    const swapConfirm = mounted.nodes.find(n => n.props && n.props['data-field-action'] === 'pause').props.onClick();
    await resolveGuardPrompt(mounted, true);
    await swapConfirm;
    await mounted.settle();
    assert(!mounted.nodes.some(n => n.props && n.props['data-field-eta-form']), 'R2-A3: 确认互换后关闭 ETA 表单');
    assert(mounted.nodes.some(n => n.props && n.props['data-field-pause-form']), 'R2-A3: 确认互换后打开暂停表单');
    assert.equal(WorkbenchGuards.hasDirty(), false, 'R2-A3: 新开的未修改暂停表单保持干净');

    // Confirming collapse from dirty pause form clears draft and collapses row.
    mounted.nodes.find(n => n.props && n.props['aria-label'] === '暂停原因').props.onChange({ target: { value: '等模具' } });
    await mounted.settle();
    const collapseConfirm = rowButtonsOf(mounted, taskRef)[1].props.onClick();
    await resolveGuardPrompt(mounted, true);
    await collapseConfirm;
    await mounted.settle();
    assert(!mounted.nodes.some(n => n.props && n.props.className === 'field-detail'), 'R2-A3: 确认后收起当前行');
    assert.equal(WorkbenchGuards.hasDirty(), false, 'R2-A3: 确认收起后清空进度草稿并释放守卫');

    // Confirming refresh from dirty pause form clears draft and reloads.
    await rowButtonsOf(mounted, taskRef)[0].props.onClick();
    await mounted.settle();
    mounted.nodes.find(n => n.props && n.props['data-field-action'] === 'pause').props.onClick();
    await mounted.settle();
    mounted.nodes.find(n => n.props && n.props['aria-label'] === '暂停原因').props.onChange({ target: { value: '等治具' } });
    await mounted.settle();
    const readsBeforeConfirmRefresh = listReadCount;
    const refreshConfirm = mounted.nodes.find(n => n.props && n.props['aria-label'] === '刷新现场记录').props.onClick();
    await resolveGuardPrompt(mounted, true);
    await refreshConfirm;
    await mounted.settle();
    assert.equal(listReadCount, readsBeforeConfirmRefresh + 1, 'R2-A3: 确认刷新后执行列表重读');
    assert(!mounted.nodes.some(n => n.props && n.props['data-field-pause-form']), 'R2-A3: 确认刷新后清空进度草稿');
    assert.equal(WorkbenchGuards.hasDirty(), false, 'R2-A3: 确认刷新后释放守卫');

    // Confirming page switch from dirty pause form clears draft and navigates to page 2.
    mounted.nodes.find(n => n.props && n.props['data-field-action'] === 'pause').props.onClick();
    await mounted.settle();
    mounted.nodes.find(n => n.props && n.props['aria-label'] === '暂停原因').props.onChange({ target: { value: '换产线' } });
    await mounted.settle();
    const pageConfirm = lastPagerProps.onPage(2);
    await resolveGuardPrompt(mounted, true);
    await pageConfirm;
    await mounted.settle();
    assert.equal(calls.filter(c => c.kind === 'view').at(-1).body.page, 2, 'R2-A3: 确认翻页后请求第 2 页');
    assert.equal(WorkbenchGuards.hasDirty(), false, 'R2-A3: 确认翻页后释放守卫');

    // Return to page 1 and re-open task before step 5.
    lastPagerProps.onPage(1);
    await mounted.settle();
    await rowButtonsOf(mounted, taskRef)[0].props.onClick();
    await mounted.settle();
  }

  // 5. Historical plan hides progress buttons.
  isCurrentOfficial = false;
  mounted.nodes.find(n => n.props && n.props['aria-label'] === '刷新现场记录').props.onClick();
  await mounted.settle();
  assert(!mounted.nodes.some(n => n.props && n.props['data-field-progress']), '历史计划不展示现场进度动作');
  mounted.unmount();

  // 6. P5/A1 + R2-A4: Row right-side button aria-expanded & dynamic aria-label; collapsing current row while unconfirmed keeps pending replay/abandon & dirty guard without prompting, replay confirmed 409 shows one-shot verdict; on page 2, collapsing while unconfirmed and then replay-commit or abandon both preserve page=2.
  isCurrentOfficial = true;
  currentTask = {
    ...currentTask,
    execution: { ...partialExecution, open_pause: { pause_ref: ref(310), paused_at: '2026-12-05T10:00:00', reason: '原暂停' } },
  };
  const replayMount = host.mount(FieldWorkspace, { initialContext: { plan_ref: planRef, plan_pinned: true, task_ref: taskRef }, onNavigate() {} });
  await replayMount.settle();
  {
    const [expLink, expChevron] = rowButtonsOf(replayMount, taskRef);
    const [colLink, colChevron] = rowButtonsOf(replayMount, otherTaskRef);
    assert.equal(expLink.props['aria-expanded'], true, 'R2-A4: 展开行左侧按钮 aria-expanded=true');
    assert.equal(expChevron.props['aria-expanded'], true, 'R2-A4: 展开行右侧按钮 aria-expanded=true');
    assert.equal(expChevron.props['aria-label'], '收起报工 B-FIELD 10 车削 · 共同工序', 'R2-A4: 展开行右侧按钮读屏名称为收起报工');
    assert.equal(colLink.props['aria-expanded'], false, 'R2-A4: 收起行左侧按钮 aria-expanded=false');
    assert.equal(colChevron.props['aria-expanded'], false, 'R2-A4: 收起行右侧按钮 aria-expanded=false');
    assert.equal(colChevron.props['aria-label'], '查看报工 B-OTHER 20 铣削 · 共同工序', 'R2-A4: 收起行右侧按钮读屏名称为查看报工');
  }
  nextCancelMode = 'unknown_503';
  await replayMount.nodes.find(n => n.props && n.props['data-field-action'] === 'cancel-pause').props.onClick();
  await replayMount.settle();
  assert(replayMount.nodes.some(n => n.props && n.props['data-field-progress-pending']), 'P5: 503 保持未决重放区');
  const [openedLinkBtn, openedChevronBtn] = rowButtonsOf(replayMount, taskRef);
  assert.equal(openedLinkBtn.props.disabled, false, 'P5/A1: 未决态当前行批次号链接可点击收起');
  assert.equal(openedChevronBtn.props.disabled, false, 'P5/A1: 未决态当前行右侧收起按钮可点击收起');
  for (const btn of rowButtonsOf(replayMount, otherTaskRef)) {
    assert.equal(btn.props.disabled, true, 'P5/A1: 未决态异行按钮保持锁定');
  }
  const readsBeforeCollapse = listReadCount;
  const promptsBeforePendingCollapse = guardPromptCount;
  await openedChevronBtn.props.onClick();
  await replayMount.settle();
  assert.equal(guardPromptCount, promptsBeforePendingCollapse, 'R2-A3: 未决静置收起当前行不弹确认');
  assert.equal(listReadCount, readsBeforeCollapse, 'P5/A1: 未决态收起当前行只读结束详情，不触发列表刷新或放弃重放');
  assert(!replayMount.nodes.some(n => n.props && n.props.className === 'field-detail'), 'P5/A1: 点击当前行按钮真实收起 FieldDetail');
  assert(!replayMount.nodes.some(n => n.props && n.props['data-field-progress']), 'P5/A1: 真实收起详情后原 ProgressPanel 卸载并注销归属');
  assert.equal(rowButtonsOf(replayMount, taskRef)[1].props['aria-expanded'], false, 'R2-A4: 收起后右侧按钮 aria-expanded=false');
  assert.equal(rowButtonsOf(replayMount, taskRef)[1].props['aria-label'], '查看报工 B-FIELD 10 车削 · 共同工序', 'R2-A4: 收起后右侧按钮读屏名称切回查看报工');
  assert.equal(WorkbenchGuards.hasDirty(), true, 'P5/A1: 收起详情后工作区继续持有离开守卫');
  assert(replayMount.nodes.some(n => n.props && n.props['data-field-progress-pending']), 'P5/A1: 收起详情后顶栏继续保留未决重放与放弃入口');
  for (const refId of [taskRef, otherTaskRef]) {
    for (const btn of rowButtonsOf(replayMount, refId)) {
      assert.equal(btn.props.disabled, true, 'P5/A1: 未决态详情收起后所有行保持关闭不可展开');
    }
  }
  nextCancelMode = 'confirmed_409';
  await replayMount.nodes.find(n => n.props && n.props['data-field-action'] === 'progress-replay').props.onClick();
  await replayMount.settle();
  assert(!replayMount.nodes.some(n => n.props && n.props['data-field-progress-pending']), 'P5: 重放终拒后关闭未决重放区');
  const replayVerdict = replayMount.nodes.find(n => n.props && n.props['data-field-progress-replay-rejected']);
  assert(replayVerdict && text(replayVerdict).includes('另一笔暂停让机记录'), 'P5: 真实收起详情后重放终拒在工作区会话区一次性展示终态结论');
  assert.equal(WorkbenchGuards.hasDirty(), false, 'P5: 重放终拒后释放离开守卫');
  for (const btn of rowButtonsOf(replayMount, taskRef)) {
    assert.equal(btn.props.disabled, false, 'P5: 重放终拒退出未决态后任务行恢复可点击');
  }
  replayMount.nodes.find(n => n.props && n.props['aria-label'] === '刷新现场记录').props.onClick();
  await replayMount.settle();
  assert(!replayMount.nodes.some(n => n.props && n.props['data-field-progress-replay-rejected']), 'P5: 刷新后撤下一次性重放终态结论');

  // R2-A3 (pinned plan): unpinning ("跟随最新正式计划") also guards dirty progress draft (cancel preserves input with 0 reads; confirm clears & unpins).
  currentTask = { ...currentTask, execution: { ...partialExecution } };
  replayMount.nodes.find(n => n.props && n.props['aria-label'] === '刷新现场记录').props.onClick();
  await replayMount.settle();
  await rowButtonsOf(replayMount, taskRef)[0].props.onClick();
  await replayMount.settle();
  replayMount.nodes.find(n => n.props && n.props['data-field-action'] === 'pause').props.onClick();
  await replayMount.settle();
  replayMount.nodes.find(n => n.props && n.props['aria-label'] === '暂停原因').props.onChange({ target: { value: '解除固定前未保存暂停' } });
  await replayMount.settle();
  {
    const callsBeforeCancelUnpin = calls.length;
    const cancelUnpin = replayMount.nodes.find(n => n.props && n.props['data-field-action'] === 'follow-latest').props.onClick();
    await resolveGuardPrompt(replayMount, false);
    await cancelUnpin;
    assert.equal(calls.length, callsBeforeCancelUnpin, 'R2-A3(解除固定): 取消确认时 0 网络请求');
    assert.equal(replayMount.nodes.find(n => n.props && n.props['aria-label'] === '暂停原因').props.value, '解除固定前未保存暂停', 'R2-A3(解除固定): 取消确认保留暂停输入');
    const confirmUnpin = replayMount.nodes.find(n => n.props && n.props['data-field-action'] === 'follow-latest').props.onClick();
    await resolveGuardPrompt(replayMount, true);
    await confirmUnpin;
    await replayMount.settle();
    assert(!replayMount.nodes.some(n => n.props && n.props['data-field-action'] === 'follow-latest'), 'R2-A3(解除固定): 确认后退出固定态');
    assert(!replayMount.nodes.some(n => n.props && n.props['data-field-pause-form']), 'R2-A3(解除固定): 确认后清空进度草稿');
    assert.equal(WorkbenchGuards.hasDirty(), false, 'R2-A3(解除固定): 确认后释放守卫');
  }

  // R2-A4: On page 2, trigger unconfirmed pause -> collapse current row without prompt -> replay commit & abandon both preserve page=2.
  lastPagerProps.onPage(2);
  await replayMount.settle();
  assert.equal(calls.filter(c => c.kind === 'view').at(-1).body.page, 2, 'R2-A4 前置：进入第 2 页');
  // (a) Replay commit preserves page 2 after collapsing current row while unconfirmed.
  await rowButtonsOf(replayMount, taskRef)[0].props.onClick();
  await replayMount.settle();
  replayMount.nodes.find(n => n.props && n.props['data-field-action'] === 'pause').props.onClick();
  await replayMount.settle();
  replayMount.nodes.find(n => n.props && n.props['aria-label'] === '暂停原因').props.onChange({ target: { value: '第2页未决重放保页' } });
  await replayMount.settle();
  nextPauseMode = 'unknown_503';
  await replayMount.nodes.find(n => n.props && n.props['data-field-pause-form']).props.onSubmit({ preventDefault() {} });
  await replayMount.settle();
  const promptsBeforePage2Collapse1 = guardPromptCount;
  await rowButtonsOf(replayMount, taskRef)[1].props.onClick();
  await replayMount.settle();
  assert.equal(guardPromptCount, promptsBeforePage2Collapse1, 'R2-A3/A4: 第 2 页未决静置收起当前行不弹确认');
  assert(!replayMount.nodes.some(n => n.props && n.props.className === 'field-detail'), 'R2-A4: 第 2 页未决态收起详情');
  nextPauseMode = 'ok';
  onPauseCommit = call => {
    currentTask = {
      ...currentTask,
      execution: {
        ...currentTask.execution,
        open_pause: { pause_ref: ref(299), paused_at: '2026-12-05T10:30:00', reason: call.body.input.reason },
      },
    };
  };
  await replayMount.nodes.find(n => n.props && n.props['data-field-action'] === 'progress-replay').props.onClick();
  await replayMount.settle();
  onPauseCommit = null;
  const viewAfterReplayCommit = calls.filter(c => c.kind === 'view').at(-1).body;
  assert.equal(viewAfterReplayCommit.page, 2, 'R2-A4: 第 2 页未决收起后重放确收必须携带 page=2 重读');
  assert.equal(viewAfterReplayCommit.check_task_ref, undefined, 'R2-A4: 详情已收起时不传 check_task_ref');
  assert.equal(lastPagerProps.page.number, 2, 'R2-A4: 重放确收后仍停在第 2 页');
  assert.equal(WorkbenchGuards.hasDirty(), false, 'R2-A4: 重放确收后释放离开守卫');
  await rowButtonsOf(replayMount, taskRef)[0].props.onClick();
  await replayMount.settle();
  assert(replayMount.nodes.some(n => n.props && n.props['data-field-action'] === 'cancel-pause'), 'R3: 登记暂停重放确收后该工序真实投影 open_pause 并显示「取消暂停」');
  assert(!replayMount.nodes.some(n => n.props && n.props['data-field-action'] === 'pause'), 'R3: 已暂停工序不再显示「登记暂停」');

  // (b) Abandon preserves page 2 after collapsing current row while unconfirmed (verified on another unpaused operation).
  await rowButtonsOf(replayMount, otherTaskRef)[0].props.onClick();
  await replayMount.settle();
  replayMount.nodes.find(n => n.props && n.props['data-field-action'] === 'pause').props.onClick();
  await replayMount.settle();
  replayMount.nodes.find(n => n.props && n.props['aria-label'] === '暂停原因').props.onChange({ target: { value: '第2页未决放弃保页' } });
  await replayMount.settle();
  nextPauseMode = 'unknown_503';
  await replayMount.nodes.find(n => n.props && n.props['data-field-pause-form']).props.onSubmit({ preventDefault() {} });
  await replayMount.settle();
  const promptsBeforePage2Collapse2 = guardPromptCount;
  await rowButtonsOf(replayMount, otherTaskRef)[1].props.onClick();
  await replayMount.settle();
  assert.equal(guardPromptCount, promptsBeforePage2Collapse2, 'R2-A3/A4: 第 2 页未决静置收起当前行不弹确认（放弃分支）');
  replayMount.nodes.find(n => n.props && n.props['data-field-action'] === 'progress-abandon').props.onClick();
  await replayMount.settle();
  const viewAfterAbandon = calls.filter(c => c.kind === 'view').at(-1).body;
  assert.equal(viewAfterAbandon.page, 2, 'R2-A4: 第 2 页未决收起后主动放弃必须携带 page=2 重读');
  assert.equal(viewAfterAbandon.check_task_ref, undefined, 'R2-A4: 详情已收起放弃时不传 check_task_ref');
  assert.equal(lastPagerProps.page.number, 2, 'R2-A4: 主动放弃后仍停在第 2 页');
  assert.equal(WorkbenchGuards.hasDirty(), false, 'R2-A4: 主动放弃后释放离开守卫');

  unsubGuards();
  replayMount.unmount();
}

function testBatchPinUI() {
  const files = ['WorkbenchFormat.js', 'WorkbenchTerms.js', 'BatchTable.jsx', 'BatchDetail.jsx'];
  const map = compileMap(files);
  const ctx = vm.createContext({ console, Math, Number, String, Boolean, Array, Object, JSON, Set, Map, Date, RegExp });
  ctx.window = ctx;
  const { React, host } = makeReact(ctx);
  const stubs = {
    'shared/runtime/react.js': { default: React, ...React },
    'shared/contract/kit.js': { isDate: () => true },
    'RunGenerationContract.js': { objectiveLabel: String },
    'BatchContract.js': {
      default: {
        columns: [['business_code', '批次号', 140], ['plan_code', '计划号', 100], ['part_no', '图号', 140], ['quantity', '数量', 80], ['due_date', '交期', 100], ['progress', '工序进度', 120], ['priority', '优先级', 80], ['ready_status', '齐套', 80], ['status', '状态', 80]],
        label: (_k, v) => String(v || '—'), readyLabel: v => String(v || '—'), reason: () => '',
        membership: m => (m && m.state === 'in_plan' ? '在当前正式计划里' : '不在当前正式计划里'), amount: String,
      },
    },
    'BatchAPI.js': { default: {} },
    'BatchControls.jsx': { rawDateEntries: () => null },
    'shared/session/query.js': { useQuery: () => ({ loading: false, error: null, result: null }) },
    'ResourceControls.jsx': {
      Button: p => React.createElement('button', { ...p, disabled: Boolean(p.disabled || p.reason) }, p.children),
      Modal: () => null, ErrorBox: () => null, EmptyState: () => null, Issues: () => null,
    },
    'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
  };
  for (const name of files) {
    if (ctx.__wbRuntime) { for (const [k, v] of Object.entries(stubs)) ctx.__wbRuntime.setStub(k, v); }
    vm.runInContext(map.get(name), ctx, { filename: name });
    for (const [k, v] of Object.entries(stubs)) ctx.__wbRuntime.setStub(k, v);
  }
  const { BatchTable } = ctx.__wbRuntime.getModule('BatchTable.jsx');
  const { BatchDetail } = ctx.__wbRuntime.getModule('BatchDetail.jsx');
  const pinnedCalls = [];
  const pinOk = { allowed: true, reason_code: null, reason: '' };
  const pinNotInPlan = { allowed: false, reason_code: 'not_in_plan', reason: '不在当前正式计划里，不能钉死。' };
  const pinPaused = { allowed: false, reason_code: 'operation_paused', reason: '该批次有工序处于暂停让机状态，请先取消暂停或复工报工后再钉死。' };
  const inPlanRow = {
    ref: ref(301), business_code: 'B-PIN', plan_code: 'P1', label: '轴', status: 'processing', display_ready_status: 'yes',
    pinned: true, plan_membership: { state: 'in_plan' }, pin_action: pinOk, write_context: {},
    fields: { quantity: 10, due_date: '2026-12-20', priority: 'urgent', ready_date: '2026-12-01', remark: '' },
    relationships: { part_no: 'P-1', part_name: '轴', operation_count: 2, completed_count: 0, gap_count: 0, execution_reference_count: 0, outsourcing_reference_count: 0 },
  };
  const outPlanRow = { ...inPlanRow, ref: ref(302), business_code: 'B-OUT', pinned: false, plan_membership: { state: 'not_in_plan' }, pin_action: pinNotInPlan };
  const pausedRow = { ...inPlanRow, ref: ref(303), business_code: 'B-PAUSE', pinned: false, plan_membership: { state: 'in_plan' }, pin_action: pinPaused };
  const resumedRow = { ...inPlanRow, ref: ref(304), business_code: 'B-RESUME', pinned: false, plan_membership: { state: 'in_plan' }, pin_action: pinOk };
  const withdrawnPinnedRow = { ...inPlanRow, ref: ref(305), business_code: 'B-WPIN', pinned: true, plan_membership: { state: 'not_in_plan' }, pin_action: pinOk };
  const tableMount = host.mount(BatchTable, {
    rows: [inPlanRow, outPlanRow, pausedRow, resumedRow, withdrawnPinnedRow], scope: { column_filters: {}, sort: 'business_code', direction: 'asc' },
    selected: [], setSelected() {}, onOpen() {}, onDelete() {}, onPin: r => pinnedCalls.push(r.ref),
    onSort() {}, onFilter() {}, onClear() {}, onRetry() {}, error: null, loading: false, disabled: false,
  });
  assert(text(tableMount.tree).includes('已钉死'), 'BatchTable 显示已钉死标记');
  const pinBtnOf = r => tableMount.nodes.find(n => n.props && n.props['data-batch-pin-action'] === r.ref);
  const unpinBtn = pinBtnOf(inPlanRow);
  const outPinBtn = pinBtnOf(outPlanRow);
  const pausedPinBtn = pinBtnOf(pausedRow);
  const resumedPinBtn = pinBtnOf(resumedRow);
  const withdrawnUnpinBtn = pinBtnOf(withdrawnPinnedRow);
  assert.equal(text(unpinBtn).trim(), '解除钉死');
  assert(!unpinBtn.props.disabled);
  assert(outPinBtn.props.disabled && outPinBtn.props.reason === pinNotInPlan.reason);
  assert.equal(text(pausedPinBtn).trim(), '钉死');
  assert(pausedPinBtn.props.disabled && pausedPinBtn.props.reason === pinPaused.reason, 'A12: BatchTable 开放暂停正式批次禁用钉死并显示后端原因');
  assert.equal(text(resumedPinBtn).trim(), '钉死');
  assert(!resumedPinBtn.props.disabled && resumedPinBtn.props.reason === '', 'A12: BatchTable 取消暂停或复工后恢复可钉死');
  assert.equal(text(withdrawnUnpinBtn).trim(), '解除钉死');
  assert(!withdrawnUnpinBtn.props.disabled && withdrawnUnpinBtn.props.reason === '', 'A12: BatchTable 已撤出且已钉死批次仍可解除钉死');
  unpinBtn.props.onClick();
  resumedPinBtn.props.onClick();
  withdrawnUnpinBtn.props.onClick();
  assert.deepEqual(pinnedCalls, [inPlanRow.ref, resumedRow.ref, withdrawnPinnedRow.ref]);
  tableMount.unmount();

  const detailBase = {
    operations: [], materials: { count: 0, requirements: [] }, template: { operation_count: 0, diagnostics: [] },
    split_lineage: { tier: 'main', parent: null, children: [] }, issues: [],
  };
  const mountDetailPin = row => {
    const m = host.mount(BatchDetail, {
      read: { loading: false, error: null, reload() {} }, result: { data: { ...row, ...detailBase } },
      onBack() {}, onEdit() {}, onDelete() {}, onPin: r => pinnedCalls.push('detail:' + r.ref),
      onWithdraw() {}, onSplit() {}, onUnsplit() {}, onOperation() {}, onSync() {}, onMaterials() {}, onOpenBatch() {}, onSchedule() {}, disabled: false,
    });
    const btn = m.nodes.find(n => n.props && n.props['data-batch-pin-action'] === row.ref);
    return { m, btn };
  };
  for (const [row, expectedLabel, expectedReason, clickOk] of [
    [inPlanRow, '解除钉死', '', true],
    [pausedRow, '钉死', pinPaused.reason, false],
    [resumedRow, '钉死', '', true],
    [withdrawnPinnedRow, '解除钉死', '', true],
  ]) {
    const { m, btn } = mountDetailPin(row);
    assert.equal(text(btn).trim(), expectedLabel);
    assert.equal(btn.props.reason, expectedReason);
    assert.equal(Boolean(btn.props.disabled), !clickOk);
    if (clickOk) {
      btn.props.onClick();
      assert.equal(pinnedCalls.at(-1), 'detail:' + row.ref);
    }
    m.unmount();
  }
}

function testPlanDetailsUIPausedAndContinuation() {
  const files = ['WorkbenchFormat.js', 'WorkbenchTerms.js', 'PlanDetailsUI.jsx'];
  const map = compileMap(files);
  const ctx = vm.createContext({
    console, Math, Number, String, Boolean, Array, Object, JSON, Set, Map, Date, RegExp,
    matchMedia: () => ({ matches: false }),
  });
  ctx.window = ctx;
  const { React, host } = makeReact(ctx);
  const stubs = {
    'shared/runtime/react.js': { default: React, ...React },
    'shared/contract/kit.js': { isDate: () => true },
    'RunGenerationContract.js': { objectiveLabel: String },
    'ResourceControls.jsx': { Button: p => React.createElement('button', p, p.children), Issues: () => null },
    'PlanGanttModel.js': {
      default: {
        pieceLabel: () => '整批', quantityLabel: q => q + ' 件', quantityReasons: {},
        barLabel: () => 'M1', kindLabels: { machine: '设备', operator: '人员' }, count: String,
      },
    },
    'GanttRouteList.jsx': { default: () => null },
    'PointContract.js': { default: { isPoint: () => false } },
    'WorkbenchControls.jsx': { default: { Pager: () => null, EmptyState: () => null } },
    'PlanGantt.jsx': { PlanSegmentUI: () => null },
    'WorkbenchReferences.jsx': { errorText: () => '' },
  };
  for (const name of files) {
    if (ctx.__wbRuntime) { for (const [k, v] of Object.entries(stubs)) ctx.__wbRuntime.setStub(k, v); }
    vm.runInContext(map.get(name), ctx, { filename: name });
    for (const [k, v] of Object.entries(stubs)) ctx.__wbRuntime.setStub(k, v);
  }
  const { TaskDetail } = ctx.__wbRuntime.getModule('PlanDetailsUI.jsx');
  const planRef = ref(400);
  const makeProps = task => ({
    data: { plan: { plan_ref: planRef, is_current_official: true }, projections: { baseline: { state: 'unavailable' } } },
    prepared: {
      labels: new Map(), comparisons: new Map(), deliveryRisks: new Map(),
      taskIndex: new Map([[task.task_ref, { start: Date.parse(task.start + 'Z'), end: Date.parse(task.end + 'Z'), task }]]),
      taskResources: new Map(),
    },
    graph: { graph: { state: 'unavailable' } },
    selected: { task, before: false },
    onSelect() {}, onRelated() {}, onCollapse: null, renderTrial: () => null, onField() {},
    scope: {}, query: {}, disabled: false, baselineSlice: {}, graphSlice: {},
  });

  // 1. Continuation row displays "保留原因: 在制续占" and "预计完工".
  const contTask = {
    task_ref: ref(401), operation_ref: ref(411), plan_ref: planRef, batch_id: 'B-CONT', sequence: 10, process_label: '车削',
    quantity: 10, remaining_quantity: 6, batch_quantity: 10, quantity_basis: 'run_admission', quantity_reason: null,
    retention_reason: 'wip_continuation', slot_quantity: null, required_standard_hours: null,
    start: '2026-12-05T08:00:00', end: '2026-12-05T11:30:00', occupied_segments: [],
  };
  const contMount = host.mount(TaskDetail, makeProps(contTask));
  const contText = text(contMount.tree);
  assert(contText.includes('在制续占') && contText.includes('预计完工'), '在制续占详情显示保留原因与预计完工');
  contMount.unmount();

  // 2. Paused remainder row displays full target quantity, remaining slot quantity, standard effort, and start/end.
  const pausedTask = {
    task_ref: ref(402), operation_ref: ref(412), plan_ref: planRef, batch_id: 'B-PAUSE', sequence: 20, process_label: '铣削',
    quantity: 20, remaining_quantity: 12, batch_quantity: 20, quantity_basis: 'run_admission', quantity_reason: null,
    retention_reason: 'none', slot_quantity: 12, required_standard_hours: 6.5,
    start: '2026-12-05T13:00:00', end: '2026-12-05T19:30:00',
    occupied_segments: [{ start: '2026-12-05T08:00:00', end: '2026-12-05T10:00:00' }, { start: '2026-12-05T13:00:00', end: '2026-12-05T19:30:00' }],
  };
  const pausedMount = host.mount(TaskDetail, makeProps(pausedTask));
  const pausedText = text(pausedMount.tree);
  for (const expected of ['全单目标件数', '20 件', '本次剩余排槽件数', '12 件', '本次标准需求', '6.50 小时']) {
    assert(pausedText.includes(expected), '暂停余段详情应包含：' + expected);
  }
  pausedMount.unmount();

  // 3. Completed execution seed (report_protected, remaining_quantity=0, multi-segment) must NOT be misclassified as paused remainder.
  const completedSeedTask = {
    task_ref: ref(403), operation_ref: ref(413), plan_ref: planRef, batch_id: 'B-DONE', sequence: 10, process_label: '车削',
    quantity: 20, remaining_quantity: 0, batch_quantity: 20, quantity_basis: 'run_admission', quantity_reason: null,
    retention_reason: 'report_protected', slot_quantity: null, required_standard_hours: null,
    start: '2026-12-05T08:00:00', end: '2026-12-05T14:00:00',
    occupied_segments: [{ start: '2026-12-05T08:00:00', end: '2026-12-05T10:00:00' }, { start: '2026-12-05T11:00:00', end: '2026-12-05T14:00:00' }],
  };
  const doneMount = host.mount(TaskDetail, makeProps(completedSeedTask));
  const doneText = text(doneMount.tree);
  assert(doneText.includes('报工保护') && doneText.includes('本工序目标量'), '已完工多段执行种子应显示本工序目标量与报工保护');
  assert(!doneText.includes('本次剩余排槽件数'), '已完工执行种子绝不能被误判为暂停余段');
  doneMount.unmount();
}

async function testBatchWorkspacePinReplayAndBulkPinRemoved() {
  const files = ['shared/contract/kit.js', 'shared/network/transport.js', 'shared/session/command-session.js', 'resource-api.js', 'WorkbenchGuards.js', 'BatchContract.js', 'BatchAPI.js', 'BatchWorkspace.jsx'];
  const map = compileMap(files);
  const ctx = vm.createContext({
    console, Math, Number, String, Boolean, Array, Object, JSON, Set, Map, Date, RegExp, URL, URLSearchParams, FormData, AbortController, Promise,
    addEventListener() {}, removeEventListener() {},
    crypto: makeDistinctCrypto(),
  });
  ctx.window = ctx;
  const { React, host } = makeReact(ctx);
  const batchRef = ref(501);
  const pinCalls = [];
  let failOnce = true;
  const row = {
    ref: batchRef, business_code: 'B-REPLAY', plan_code: 'P1', label: '主轴', status: 'processing', display_ready_status: 'yes',
    pinned: false, plan_membership: { state: 'in_plan' }, pin_action: { allowed: true, reason_code: null, reason: '' }, write_context: { write_token: 'w'.repeat(32) },
    fields: { quantity: 10, due_date: '2026-12-20', priority: 'urgent', ready_date: '2026-12-01', remark: '' },
    relationships: { part_no: 'P-1', part_name: '主轴', operation_count: 1, completed_count: 0, gap_count: 0, execution_reference_count: 0, outsourcing_reference_count: 0 },
  };
  const cmdOk = data => ({ ...envelope(data), committed: true, result: 'committed', receipt_ref: 'c'.repeat(32) });
  browser(ctx, routeFetch({
    'POST /api/workbench/v1/entities/batch/query': () => envelope({ entities: [row], page: { number: 1, size: 20, total: 1, pages: 1, has_more: false } }),
    'POST /api/workbench/v1/entities/batch/*/pin': call => {
      pinCalls.push(call.body);
      if (failOnce) {
        failOnce = false;
        return json(failure('service_unavailable', '服务暂不可用。', { retryable: true }), 503);
      }
      row.pinned = true;
      return cmdOk({ pinned: true });
    },
  }));
  let capturedTableProps = null;
  const stubs = {
    'shared/runtime/react.js': { default: React, ...React },
    'shared/session/query.js': {
      useQuery: (_fn, _deps, opts = {}) => ({
        loading: false, error: null,
        result: opts.enabled === false ? null : { data: { entities: [row], page: { number: 1, size: 20, total: 1, pages: 1 } }, meta: { snapshot_ref: 's'.repeat(32) } },
        reload() {}, reloadAndWait: async () => ({ data: { entities: [row] }, meta: { snapshot_ref: 's'.repeat(32) } }),
      }),
      useSnapshotTicket: snap => ({ current: snap, markStale() {}, withFresh: fn => fn(snap) }),
    },
    'shared/session/write-basis.js': { useWriteBasis: (_l, r) => ({ current: r, usable: () => true, publish() {}, fail() {} }) },
    'shared/session/preview-session.js': { usePublishedPreview: () => ({ loading: false, value: null, clear() {}, withdraw() {}, run() {} }) },
    'shared/session/subject-lifecycle.js': { isEntityNotFound: () => false, useSubjectLifecycle: () => ({ retired: false, retire() {} }) },
    'ResourceControls.jsx': {
      Button: p => React.createElement('button', p, p.children),
      Modal: () => null, ErrorBox: p => p.error ? React.createElement('div', { role: 'alert' }, p.error.message || String(p.error)) : null,
      Icon: () => null, Pager: () => null, Field: () => null,
    },
    'WorkbenchPageContext.jsx': { default: { useSnapshot() {}, usePageLocate: () => ({ consumeEntry() {} }) } },
    'BatchDetail.jsx': { default: () => null },
    'BatchTable.jsx': { default: p => { capturedTableProps = p; return React.createElement('div', { 'data-batch-table': true }); } },
    'BatchForms.jsx': { default: {} },
    'BatchOperationEditor.jsx': { default: () => null },
    'BatchMaterialEditor.jsx': { default: () => null },
    'BatchFiles.jsx': { default: () => null },
    'BatchWithdrawDialog.jsx': { default: () => null },
    'ResourceForms.jsx': { SavedNotice: p => React.createElement('div', { 'data-saved-notice': true }, p.notice.message), savedNotice: () => ({ message: 'saved', issues: [] }) },
  };
  for (const name of files) {
    if (ctx.__wbRuntime) { for (const [k, v] of Object.entries(stubs)) ctx.__wbRuntime.setStub(k, v); }
    vm.runInContext(map.get(name), ctx, { filename: name });
    for (const [k, v] of Object.entries(stubs)) ctx.__wbRuntime.setStub(k, v);
  }
  const { APSBatchAPI } = ctx.__wbRuntime.getModule('BatchAPI.js');
  assert.equal(APSBatchAPI.bulkPin, undefined, '零调用的 BatchAPI.bulkPin 必须已删除');
  const batchContractMod = ctx.__wbRuntime.getModule('BatchContract.js');
  assert.equal(batchContractMod.pinReason, undefined, 'A12: 前端自推 BatchContract.pinReason 必须已归零移除');
  assert.equal(batchContractMod.default.pinReason, undefined, 'A12: APSBatchContract.pinReason 必须已归零移除');
  const { BatchWorkspace } = ctx.__wbRuntime.getModule('BatchWorkspace.jsx');
  const mounted = host.mount(BatchWorkspace, { initialContext: {}, onNav() {} });
  await mounted.settle();
  await capturedTableProps.onPin(row);
  await mounted.settle();
  assert.equal(pinCalls.length, 1);
  const replayBtn = mounted.nodes.find(n => n.props && n.props['data-batch-pin-replay']);
  assert(replayBtn, '批次页钉死结果未知时展示未决重放入口');
  await replayBtn.props.onClick();
  await mounted.settle();
  assert.equal(pinCalls.length, 2);
  assert.equal(pinCalls[1].request_key, pinCalls[0].request_key, '批次页钉死重放必须复用原 request_key');
  assert(!mounted.nodes.some(n => n.props && n.props['data-batch-pin-pending']), '批次页钉死重放成功后关闭未决提示条');
  mounted.unmount();
}

function testSegmentRolePresentationAndEffort() {
  const files = [
    'WorkbenchFormat.js', 'WorkbenchTerms.js', 'FieldContract.js', 'PointContract.js', 'PointGanttModel.js',
    'SegmentLaneModel.js', 'PlanGanttModel.js', 'DashboardTimelineModel.js', 'RunCandidateModel.js', 'RunBaselineModel.js',
    'RunOperationEffort.jsx', 'RunCandidateControls.jsx',
  ];
  const map = compileMap(files);
  const ctx = vm.createContext({
    console, Math, Number, String, Boolean, Array, Object, JSON, Set, Map, Date, RegExp,
    matchMedia: () => ({ matches: false }),
  });
  ctx.window = ctx;
  const { React, host } = makeReact(ctx);
  const stubs = {
    'shared/runtime/react.js': { default: React, ...React },
    'shared/contract/kit.js': { isDate: () => true },
    'DashboardAnalysisAPI.js': { isMachineTask: () => true },
    'RunGenerationContract.js': { default: { objectiveLabel: String }, objectiveLabel: String },
    'ResourceControls.jsx': { Pager: () => null, Button: p => React.createElement('button', p, p.children) },
    'WorkbenchReferences.jsx': { WorkbenchReference: () => null, WorkbenchError: () => null },
    'RunReasons.jsx': { Reasons: () => null },
    'GanttRouteList.jsx': { default: () => null },
  };
  for (const name of files) {
    if (ctx.__wbRuntime) { for (const [k, v] of Object.entries(stubs)) ctx.__wbRuntime.setStub(k, v); }
    vm.runInContext(map.get(name), ctx, { filename: name });
    for (const [k, v] of Object.entries(stubs)) ctx.__wbRuntime.setStub(k, v);
  }
  const Seg = ctx.__wbRuntime.getModule('SegmentLaneModel.js');
  const CandModel = ctx.__wbRuntime.getModule('RunCandidateModel.js');
  const BaseModel = ctx.__wbRuntime.getModule('RunBaselineModel.js');
  const PlanModel = ctx.__wbRuntime.getModule('PlanGanttModel.js');
  const DashModel = ctx.__wbRuntime.getModule('DashboardTimelineModel.js');
  const EffortMod = ctx.__wbRuntime.getModule('RunOperationEffort.jsx');
  const ControlsMod = ctx.__wbRuntime.getModule('RunCandidateControls.jsx');

  const m1 = { ref: ref(601), label: '车床M1' }, m2 = { ref: ref(602), label: '铣床M2' };
  const o1 = { ref: ref(611), label: '张三' }, o2 = { ref: ref(612), label: '李四' };
  const actualSeg = { role: 'actual', start: '2026-12-05T08:00:00', end: '2026-12-05T12:00:00', machine: m1, operator: o1 };
  const plannedSeg = { role: 'planned', start: '2026-12-05T13:00:00', end: '2026-12-05T17:00:00', machine: m2, operator: o2 };
  const legacySeg = { start: '2026-12-05T08:00:00', end: '2026-12-05T12:00:00', machine: m1, operator: o1 };
  const task = {
    row_ref: ref(620), task_ref: ref(620), operation_ref: ref(621), batch_ref: ref(622),
    batch_id: 'B-SEG', batch_label: 'B-SEG', part_label: '端盖', sequence: 10, process_label: '车削', piece_id: null,
    quantity: 10, batch_quantity: 10, slot_quantity: null, source: 'internal', retention_reason: 'wip_continuation',
    start: '2026-12-05T08:00:00', end: '2026-12-05T17:00:00', span_hours: 9, machine: m2, operator: o2, supplier: null,
    occupied_machine_refs: [m1.ref, m2.ref], occupied_operator_refs: [o1.ref, o2.ref],
    occupied_segments: [actualSeg, plannedSeg], data_gaps: [],
    due_date: '2026-12-08', due_state: 'specified', due_issue: null,
    execution_at_generation: null,
    operation_effort: {
      allocation_state: 'retained', state: 'retained_continuation', effort_basis: 'runtime_requirement_v1',
      requirement_role: 'retained', setup_state: 'retained_in_execution',
      setup_standard_hours: null, processing_standard_hours: null, required_standard_hours: null,
      target_quantity: 10, quantity_basis: 'batch', execution_target_quantity: 10, execution_quantity_basis: 'batch', remaining_quantity: 5,
      evidence_source: null, standard: { setup_standard_hours: 0.5, unit_standard_hours: 0.4, standard_total_hours: 4.5, target_quantity: 10, remaining_quantity: 5, state: 'complete', reason: null },
      data_gaps: [],
    },
  };

  assert.equal(Seg.segmentOrdinal(0, 2, actualSeg), '第 1 / 2 段实绩：');
  assert.equal(Seg.segmentOrdinal(1, 2, plannedSeg), '第 2 / 2 段计划：');
  assert.equal(Seg.segmentOrdinal(0, 2, legacySeg), '第 1 / 2 段实占：');

  const candPlannedTitle = CandModel.title(task, 1);
  assert(candPlannedTitle.includes('第 2 / 2 段计划：') && !candPlannedTitle.includes('段实占') && !candPlannedTitle.includes('段实绩'), '候选甘特计划段悬停不标为实占/实绩');
  const basePlannedTitle = BaseModel.title({ comparison: { batch_label: 'B-SEG', sequence: 10, process_label: '车削', status: 'matched', comparison_available: false }, segment: task, segIndex: 1 }, 1);
  assert(basePlannedTitle.includes('第 2 / 2 段计划：') && !basePlannedTitle.includes('段实占'), '基线甘特计划段悬停不标为实占');
  const labels = new Map([[m1.ref, m1.label], [m2.ref, m2.label], [o1.ref, o1.label], [o2.ref, o2.label]]);
  const planPlannedTitle = PlanModel.taskTitle(task, 1, false);
  assert(planPlannedTitle.includes('第 2 / 2 段计划：') && !planPlannedTitle.includes('段实占'), '正式计划甘特计划段悬停不标为实占');
  // A3：正式甘特的悬浮提示和条上资源名读这一段或这道安排自己冻结的名称，不查资源目录；安排有设备而没记下名称时写「设备名称未填写」。
  const actualTitle = PlanModel.taskTitle(task, 0, false);
  assert(actualTitle.includes('车床M1 / 张三'), 'A3: 正式甘特悬浮读段名称: ' + actualTitle);
  assert.deepEqual(['machine', 'operator'].map(kind => PlanModel.barLabel({ task, seg: plannedSeg }, kind)), ['铣床M2', '李四'], 'A3: 正式甘特条读段名称');
  const wholeTask = { ...task, occupied_segments: [], machine_ref: m2.ref, machine_label: '保存时铣床', operator_ref: o2.ref, operator_label: null };
  assert.deepEqual(['machine', 'operator'].map(kind => PlanModel.barLabel({ task: wholeTask }, kind)), ['保存时铣床', '人员名称未填写'], 'A3: 正式整道条读安排行冻结名称');
  assert(PlanModel.taskTitle(wholeTask, null, false).includes('保存时铣床 / 人员名称未填写'), 'A3: 正式整道悬浮读安排行冻结名称');
  const dashPlannedTitle = DashModel.title({ task, seg: plannedSeg, segIndex: 1, point: false }, 'on_time', null);
  assert(dashPlannedTitle.includes('第 2 / 2 段计划：') && !dashPlannedTitle.includes('段实占'), '值班台时间轴计划段悬停标为计划段');

  // Detail panel must label planned segment as "计划段", never "实占段".
  const detailPlanned = host.mount(ControlsMod.Detail, {
    data: { reference: false }, prepared: { graph: null, taskIndex: new Map() }, task, segmentIndex: 1,
    onClose() {}, onRelated() {}, onCollapse: null,
  });
  const detailPlannedText = text(detailPlanned.tree);
  assert(detailPlannedText.includes('计划段') && !detailPlannedText.includes('实占段'), '选中计划段时详情标为计划段');
  detailPlanned.unmount();

  const detailActual = host.mount(ControlsMod.Detail, {
    data: { reference: false }, prepared: { graph: null, taskIndex: new Map() }, task, segmentIndex: 0,
    onClose() {}, onRelated() {}, onCollapse: null,
  });
  assert(text(detailActual.tree).includes('实绩段'), '选中实绩段时详情标为实绩段');
  detailActual.unmount();

  // Effort panel with showMachines separates 实际设备 (M1) from 计划段设备 (M2) and renders retained_continuation copy without missing-effort alarm while keeping Standard block intact.
  const effortMount = host.mount(EffortMod.Effort, {
    value: { ...task.operation_effort, machine_basis: 'saved_arrangement', machine: m2, arrangement: task, source: 'internal' },
    showMachines: true,
    resourceCodes: {},
  });
  const effortText = text(effortMount.tree).replace(/\s+/g, ' ');
  assert(effortText.includes('按预计完工续占，本次不计标准工时'), '续占工时展示专用词表文案');
  assert(!effortText.includes('工时需求待确认') && !effortText.includes('工时需求未保存'), '续占 null 工时不误报缺项待确认');
  assert(effortText.includes('归档工序标准记录') && effortText.includes('4.5 小时'), '续占保留全单归档工序标准记录');
  assert(effortText.includes('实际设备 车床M1'), '工时面板实际设备只列实绩段设备');
  assert(!effortText.includes('实际设备 车床M1、铣床M2') && !effortText.includes('实际设备 铣床M2'), '严禁把 planned 段设备标成实际设备');
  assert(effortText.includes('计划段设备 铣床M2'), '工时面板单独标明计划段设备');
  effortMount.unmount();
  assert.equal(EffortMod.hours(null, 'retained_continuation', String, '待确认'), '按预计完工续占，本次不计标准工时');
  assert.equal(EffortMod.hoursPair(task.operation_effort, task.operation_effort, 'required_standard_hours', String, '待确认'), '按预计完工续占，本次不计标准工时');
}

function testFourColorTierBadgeCss() {
  const colorsCss = fs.readFileSync(path.join(APP, 'styles/colors.css'), 'utf8');
  const resultCss = fs.readFileSync(path.join(APP, 'styles/34-run-result.css'), 'utf8');
  assert(!resultCss.includes('color-mix('), '34-run-result.css 不得使用 Chrome 109 不支持的 color-mix()');

  // Extract light-mode :root tokens from colors.css.
  const tokens = new Map();
  for (const m of colorsCss.matchAll(/(--[a-z0-9-]+)\s*:\s*([^;]+);/gi)) {
    tokens.set(m[1], m[2].trim());
  }
  const resolveVal = raw => {
    let val = raw.trim();
    for (let i = 0; i < 4; i += 1) {
      const m = /^var\(\s*(--[a-z0-9-]+)(?:\s*,\s*([^)]+))?\s*\)$/i.exec(val);
      if (!m) break;
      val = tokens.has(m[1]) ? tokens.get(m[1]) : (m[2] || '').trim();
    }
    return val.toLowerCase();
  };

  const tiers = ['red', 'orange', 'yellow', 'green', 'neutral'];
  const resolved = {};
  for (const tier of tiers) {
    const ruleRe = new RegExp(`\\.rd-badge\\.rd-tier-${tier}[^{]*\\{([^}]+)\\}`, 'i');
    const match = ruleRe.exec(resultCss);
    assert(match, `34-run-result.css 缺少 .rd-badge.rd-tier-${tier} 规则`);
    const body = match[1];
    const color = /(?<![a-z-])color\s*:\s*([^;]+)/i.exec(body);
    const bg = /background(?:-color)?\s*:\s*([^;]+)/i.exec(body);
    const border = /border-color\s*:\s*([^;]+)/i.exec(body);
    assert(color && bg && border, `.rd-badge.rd-tier-${tier} 必须同时定义 color、background 与 border-color`);
    resolved[tier] = { color: resolveVal(color[1]), bg: resolveVal(bg[1]), border: resolveVal(border[1]) };
  }
  for (let i = 0; i < tiers.length; i += 1) {
    for (let j = i + 1; j < tiers.length; j += 1) {
      const a = tiers[i], b = tiers[j];
      assert.notEqual(resolved[a].color, resolved[b].color, `档位 ${a} 与 ${b} 的文字色必须可区分`);
      assert.notEqual(resolved[a].bg, resolved[b].bg, `档位 ${a} 与 ${b} 的背景色必须可区分`);
      assert.notEqual(resolved[a].border, resolved[b].border, `档位 ${a} 与 ${b} 的边框色必须可区分`);
    }
  }
}

async function testFieldA11AbandonReloadMatrix() {
  const files = [
    'shared/contract/kit.js',
    'shared/network/transport.js',
    'shared/ui/file-input.js',
    'shared/session/query.js',
    'shared/session/command-session.js',
    'shared/session/write-basis.js',
    'shared/session/subject-lifecycle.js',
    'shared/session/preview-session.js',
    'shared/session/useImportFlow.js',
    'shared/ui/ImportDialogShell.jsx',
    'resource-contract.js',
    'resource-api.js',
    'WorkbenchGuards.js',
    'WorkbenchFormat.js',
    'WorkbenchDatePickerModel.js',
    'WorkbenchHandlerMemory.js',
    'WorkbenchTerms.js',
    'FieldContract.js',
    'FieldAPI.js',
    'FieldControls.jsx',
    'FieldTable.jsx',
    'FieldVoidEditor.jsx',
    'FieldDetail.jsx',
    'FieldFiles.jsx',
    'FieldWorkspace.jsx',
  ];
  const map = compileMap(files);
  const storage = new Map([['aps_workbench_handler_v1', '王班长']]);
  const ctx = vm.createContext({
    console, Math, Number, String, Boolean, Array, Object, JSON, Set, Map, Date, RegExp, URL, URLSearchParams, FormData, AbortController, DOMException, Promise,
    setTimeout, clearTimeout,
    localStorage: { getItem: k => (storage.has(k) ? storage.get(k) : null), setItem: (k, v) => storage.set(k, String(v)) },
    addEventListener() {}, removeEventListener() {},
    ResizeObserver: class { observe() {} disconnect() {} },
    innerWidth: 1280, innerHeight: 800,
    crypto: makeDistinctCrypto(),
  });
  ctx.window = ctx;
  const { React, host } = makeReact(ctx);
  const planRef = ref(700), taskRef1 = ref(701), taskRef2 = ref(702), opRef1 = ref(711), opRef2 = ref(712);
  const reportRef1 = ref(721), rev1 = ref(731);
  const grid7Cases = [
    { first: 'preview', targetStage: 'r2', reportRef: ref(722), reportNo: 'R-A11-2', rev1: ref(732), rev2: ref(733), rev3: ref(734) },
    { first: 'preview', targetStage: 'r3', reportRef: ref(723), reportNo: 'R-A11-3', rev1: ref(735), rev2: ref(736), rev3: ref(737) },
    { first: 'detail', targetStage: 'r2', reportRef: ref(724), reportNo: 'R-A11-4', rev1: ref(738), rev2: ref(739), rev3: ref(740) },
    { first: 'detail', targetStage: 'r3', reportRef: ref(725), reportNo: 'R-A11-5', rev1: ref(741), rev2: ref(742), rev3: ref(743) },
  ];
  const makeReport = (reportRef, reportNo, revisionRef, writeToken = 'v'.repeat(32)) => ({
    report_ref: reportRef, revision_ref: revisionRef, report_no: reportNo,
    recorded_plan_relation: 'current',
    completed_quantity: 1, actual_start: '2026-12-05T08:00:00', actual_end: '2026-12-05T09:00:00',
    processing_hours_applicable: true, effective_processing_hours: 1,
    actual_machine_label: 'M1', actual_operator_label: '张三', temporary_cover: false, remark: '',
    correction_history: [],
    write_context: { write_token: writeToken, capabilities: { supplement: true, correct: true, report_void: true }, blocked_reasons: [] },
  });
  const makeTask = (taskRef, opRef, code, reports = []) => ({
    task_ref: taskRef, plan_ref: planRef, operation_ref: opRef,
    batch_id: code, part_name: '主轴', operation_label: '10 车削', piece_id: null,
    source: 'internal', batch_pinned: false,
    quantity: 10, batch_quantity: 10, quantity_reason: null,
    planned_machine_label: 'M1', planned_operator_label: '张三',
    planned_start: '2026-12-05T08:00:00', planned_end: '2026-12-05T12:00:00',
    execution: {
      execution_state: reports.length ? 'partial' : 'unreported',
      data_quality: reports.length ? 'complete' : 'incomplete',
      known_completed_quantity: reports.length, remaining_quantity: 10 - reports.length, unknown_record_count: 0,
      data_gaps: [], reports, voided_reports: [],
      open_pause: null, finish_estimate: null, closed_out_maintenance: false,
      write_context: { write_token: 'w'.repeat(32), capabilities: { create: true }, blocked_reasons: [] },
    },
  });
  let activeReports = [
    makeReport(reportRef1, 'R-A11-1', rev1),
    ...grid7Cases.map(c => makeReport(c.reportRef, c.reportNo, c.rev1)),
  ];
  const replaceReport = (reportRef, reportNo, revisionRef, writeToken) => {
    activeReports = activeReports.map(row => (row.report_ref === reportRef ? makeReport(reportRef, reportNo, revisionRef, writeToken) : row));
  };
  const makeTasks = () => [makeTask(taskRef1, opRef1, 'B-A11-1', activeReports), makeTask(taskRef2, opRef2, 'B-A11-2')];
  let listReadCount = 0, detailReadCount = 0, lastViewBody = null, failListRead = false;
  let listGate = null, detailGate = null, voidPreviewGate = null, lastVoidPreviewSignal = null;
  let nextCreateMode = 'ok', nextFilePreviewMode = 'ok', nextFileConfirmMode = 'ok', previewSeq = 0;
  let nextVoidConfirmMode = 'ok', voidPreviewSeq = 0;
  const reportCreateCalls = [], fileConfirmCalls = [], voidPreviewCalls = [], voidConfirmCalls = [];
  const cmdOk = data => ({ ...envelope(data), committed: true, result: 'committed', receipt_ref: 'c'.repeat(32) });
  const listAnswer = call => {
    if (failListRead) return json(failure('service_unavailable', '列表读取失败', { retryable: true }), 503);
    const tasks = makeTasks();
    return envelope({
      scope: { plan_ref: planRef, state: 'all' },
      plan: { plan_ref: planRef, display_name: '正式计划 v1', kind: 'official', is_current_official: true, version: 1 },
      tasks,
      checked_task: call.body.check_task_ref ? { task_ref: call.body.check_task_ref, in_scope: tasks.some(t => t.task_ref === call.body.check_task_ref) } : undefined,
      page: { number: 1, size: 20, total: 2, pages: 1 },
      summary: {},
      closed_out_batches: [],
    });
  };
  const detailAnswer = call => {
    const targetRef = call.path.split('/').at(-1);
    const tasks = makeTasks();
    return envelope({ task: tasks.find(t => t.task_ref === targetRef) || tasks[0] });
  };
  browser(ctx, routeFetch({
    'POST /api/workbench/v1/execution/tasks': async call => {
      listReadCount += 1;
      lastViewBody = call.body;
      if (listGate) {
        const gate = listGate;
        listGate = null;
        await gate.promise;
      }
      return listAnswer(call);
    },
    'POST /api/workbench/v1/execution/tasks/*/reports': call => {
      reportCreateCalls.push(call.body);
      if (nextCreateMode === 'unknown_503') {
        nextCreateMode = 'ok';
        return json(failure('service_unavailable', '报工提交暂不可用。', { retryable: true }), 503);
      }
      return cmdOk({ machine_permissions_added: [] });
    },
    'POST /api/workbench/v1/execution/tasks/*': async call => {
      detailReadCount += 1;
      if (detailGate) {
        const gate = detailGate;
        detailGate = null;
        await gate.promise;
      }
      return detailAnswer(call);
    },
    'POST /api/workbench/v1/execution/reports/*/void-preview': async call => {
      const targetReportRef = call.path.split('/').at(-2);
      voidPreviewCalls.push(call.body.input);
      lastVoidPreviewSignal = call.signal;
      if (voidPreviewGate) {
        const gate = voidPreviewGate;
        voidPreviewGate = null;
        await gate.promise;
      }
      voidPreviewSeq += 1;
      const vToken = ref(780 + voidPreviewSeq);
      const afterKnown = activeReports.length - 1;
      return envelope({
        can_confirm: true,
        state: 'active',
        downstream_impacts: [],
        warnings: [],
        before: { known_completed_quantity: activeReports.length },
        after: { known_completed_quantity: afterKnown, remaining_quantity: 10 - afterKnown, execution_state: afterKnown ? 'partial' : 'unreported' },
        target_report: { report_ref: targetReportRef, original_revision_ref: call.body.input.original_revision_ref },
        write_context: { write_token: vToken, capabilities: { report_void: true }, blocked_reasons: [] },
      });
    },
    'POST /api/workbench/v1/execution/reports/*/void': call => {
      const targetReportRef = call.path.split('/').at(-2);
      voidConfirmCalls.push({ ...call.body, report_ref: targetReportRef });
      if (nextVoidConfirmMode === 'unknown_503') {
        nextVoidConfirmMode = 'ok';
        return json(failure('service_unavailable', '撤销提交暂不可用。', { retryable: true }), 503);
      }
      activeReports = activeReports.filter(row => row.report_ref !== targetReportRef);
      return cmdOk({ state: 'voided', report_ref: targetReportRef });
    },
    'POST /api/workbench/v1/execution/files/preview': () => {
      if (nextFilePreviewMode === 'fail_500') {
        nextFilePreviewMode = 'ok';
        return json(failure('server_error', '预检服务异常。'), 500);
      }
      previewSeq += 1;
      const pRef = ref(750 + previewSeq);
      return envelope({
        preview_ref: pRef,
        expires_at: new Date(Date.now() + 600000).toISOString(),
        can_confirm: true,
        summary: { total: 1, changed: 1, unchanged: 0, blank: 0, rejected: 0 },
        rows: [{ row: 2, result: 'create', delta: { fields: [], summary: '写入：数量 1' }, errors: [] }],
        write_context: { write_token: pRef, capabilities: { import_confirm: true }, blocked_reasons: [] },
      });
    },
    'POST /api/workbench/v1/execution/files/confirm': call => {
      fileConfirmCalls.push(call.body);
      if (nextFileConfirmMode === 'unknown_503') {
        nextFileConfirmMode = 'ok';
        return json(failure('service_unavailable', '导入确认暂不可用。', { retryable: true }), 503);
      }
      return cmdOk({ summary: { total: 1, changed: 1, unchanged: 0 }, machine_permissions_added: [] });
    },
  }));
  let lastEditorProps = null;
  const resourceControlsStub = {
    Button: p => React.createElement('button', { ...p, disabled: Boolean(p.disabled || p.reason) }, p.children),
    Icon: () => null,
    ErrorBox: p => p.error ? React.createElement('div', { role: 'alert' }, p.error.message || String(p.error)) : null,
    Modal: p => React.createElement('div', { 'data-modal': p.title }, p.children, p.footer),
    Issues: () => null,
    Field: p => React.createElement('label', { 'data-field-path': p.path }, p.label, p.children),
    EmptyState: p => React.createElement('div', { 'data-empty-state': p.title }, p.action || null),
    Pager: () => null,
  };
  resourceControlsStub.default = resourceControlsStub;
  const runtimeStubs = {
    'shared/runtime/react.js': { default: React, ...React },
    'FieldFilters.jsx': { default: () => null },
    'FieldDraftModel.js': { default: { continuation: () => '' } },
    'WorkbenchCaption.jsx': { default: { useCaption() {} } },
    'WorkbenchPageContext.jsx': { default: { useSnapshot() {}, usePageLocate: () => ({ unlockSidebar() {} }) } },
    'WorkbenchControls.jsx': { default: { usePrintLayout: () => false } },
    'GanttPresentation.js': { default: { axis: () => ({ ticks: [] }), taskLines: () => ({ primary: '', secondary: '' }) } },
    'GanttPresentationUI.jsx': { default: { Axis: () => null } },
    'PointContract.js': { default: { isPoint: () => false } },
    'PointGanttModel.js': { default: { instant: v => Date.parse(v + 'Z'), bounds: (s, e) => ({ start: s, end: e }) } },
    'PointGantt.jsx': { default: { Marker: 'marker' } },
    'ResourceControls.jsx': resourceControlsStub,
    'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
    'FieldEditor.jsx': { default: p => { lastEditorProps = p; return null; } },
    'RunGenerationContract.js': { objectiveLabel: String },
  };
  for (const name of files) {
    if (ctx.__wbRuntime) { for (const [k, v] of Object.entries(runtimeStubs)) ctx.__wbRuntime.setStub(k, v); }
    vm.runInContext(map.get(name), ctx, { filename: name });
    for (const [k, v] of Object.entries(runtimeStubs)) ctx.__wbRuntime.setStub(k, v);
  }
  const { FieldWorkspace } = ctx.__wbRuntime.getModule('FieldWorkspace.jsx');
  const WorkbenchGuards = ctx.__wbRuntime.getModule('WorkbenchGuards.js').default;

  let allowLeave = false;
  const unsub = WorkbenchGuards.subscribe(prompt => {
    if (prompt) WorkbenchGuards.resolvePrompt(prompt.id, allowLeave);
  });
  const mounted = host.mount(FieldWorkspace, { initialContext: { plan_ref: planRef, task_ref: taskRef1 }, onNavigate() {} });
  await mounted.settle();
  const saveStatusText = () => {
    const node = mounted.nodes.find(n => n.props && String(n.props.className || '').includes('field-save-status'));
    return node ? text(node).trim() : '';
  };
  const rowBtnOf = code => mounted.nodes.find(n => n.type === 'button' && n.props.className === 'field-link' && text(n).includes(code));
  const btnNamed = label => mounted.nodes.find(n => n.type === 'button' && text(n).trim() === label);
  const btnsNamed = label => mounted.nodes.filter(n => n.type === 'button' && text(n).trim() === label);
  const btnAria = label => mounted.nodes.find(n => n.type === 'button' && n.props['aria-label'] === label);
  const clickButton = async (btn, desc) => {
    assert(btn, '按钮不存在：' + desc);
    assert(!btn.props.disabled, '禁止点击处于禁用态的按钮：' + desc);
    return btn.props.onClick();
  };
  const clickNamed = (label, desc = label) => clickButton(btnNamed(label), desc);
  const clickAria = (label, desc = label) => clickButton(btnAria(label), desc);
  const clickRow = (code, desc = '任务行 ' + code) => clickButton(rowBtnOf(code), desc);
  const submitVoidForm = async (submitLabel) => {
    const submitBtn = btnNamed(submitLabel);
    assert(submitBtn, '撤销表单提交按钮不存在：' + submitLabel);
    assert(!submitBtn.props.disabled, '禁止提交处于禁用态的按钮：' + submitLabel);
    const formNode = mounted.nodes.find(n => n.type === 'form' && n.props['aria-label'] === '撤销这次报工');
    assert(formNode, '真实 FieldVoidEditor 表单未挂载');
    return formNode.props.onSubmit({ preventDefault() {} });
  };
  const flushTimers = async () => {
    await mounted.settle();
    await new Promise(resolve => setTimeout(resolve, 10));
    await mounted.settle();
  };

  // 格 1：报工 503 后取消放弃 -> 列表读数 +0，原 request_key 保留可重试。
  await clickNamed('新增本次报工');
  mounted.update();
  nextCreateMode = 'unknown_503';
  await lastEditorProps.command.submit('execution', 'create', taskRef1, lastEditorProps.basis.current.data.task.execution.write_context, { completed_quantity: 1, declared_operator: '王班长' });
  await mounted.settle();
  const firstReportKey = reportCreateCalls.at(-1).request_key;
  const readsBeforeCancel = listReadCount;
  allowLeave = false;
  await clickRow('B-A11-2');
  await mounted.settle();
  await lastEditorProps.onClose();
  await mounted.settle();
  assert.equal(listReadCount, readsBeforeCancel, 'A11 格1: 报工 503 取消放弃必须 +0 次回读');
  assert.equal(lastEditorProps.command.unconfirmed, true, 'A11 格1: 取消放弃保留未决态');
  await lastEditorProps.command.replay();
  await mounted.settle();
  assert.equal(reportCreateCalls.at(-1).request_key, firstReportKey, 'A11 格1: 取消放弃后原键可原样重试');
  assert.equal(listReadCount, readsBeforeCancel + 1, 'A11 格1: 重试确收后 FieldWorkspace 自动收口并按回执回读一次');
  assert.equal(saveStatusText(), '已保存并刷新最新报工。', 'A11 格1: 重试确收后自动收口展示已保存提示');

  // 格 2：报工 503 后点击另一任务行 B-A11-2 确认放弃 -> +1 回读且 check_task_ref === taskRef2；回读 503 保留放弃+刷新失败提示。
  await clickNamed('新增本次报工');
  mounted.update();
  nextCreateMode = 'unknown_503';
  await lastEditorProps.command.submit('execution', 'create', taskRef1, lastEditorProps.basis.current.data.task.execution.write_context, { completed_quantity: 1, declared_operator: '王班长' });
  await mounted.settle();
  const readsBeforeSwitch = listReadCount;
  allowLeave = true;
  failListRead = true;
  await clickRow('B-A11-2');
  await mounted.settle();
  assert.equal(listReadCount, readsBeforeSwitch + 1, 'A11 格2: 切行确认放弃触发精确 +1 次回读');
  assert.equal(lastViewBody.check_task_ref, taskRef2, 'A11 格2: 回读 check_task_ref 必须指向新选中的 next');
  assert.equal(saveStatusText(), '已放弃上次未确认提交的重试，现场记录刷新失败。请刷新现场记录。', 'A11 格2: 回读 503 保留放弃与刷新失败提示');
  failListRead = false;
  await clickAria('刷新现场记录');
  await mounted.settle();
  assert.equal(saveStatusText(), '已放弃上次未确认提交的重试，已刷新最新现场记录。', 'A11 格2: 回读恢复后显示已刷新最新现场记录');

  // 格 3 & 格 4：文件确认 503 -> 第一次重检 500 撤旧预检且页脚“重新预检” disabled === false、原键保留可重放 ->
  //            再次点击页脚“重新预检”返回 200 -> 放弃原键一次 + 延迟列表回读 +1（新预检留窗可确认）-> 随后关窗 +0。
  await clickNamed('报工文件');
  mounted.update();
  const pickXlsx = () => {
    const fileInput = mounted.nodes.find(n => n.type === 'input' && n.props.type === 'file');
    assert(fileInput && !fileInput.props.disabled, '文件选择输入框应可用');
    fileInput.props.onChange({ target: { files: [{ name: 'a11.xlsx', size: 1024 }], value: 'a11.xlsx' } });
    mounted.update();
  };
  pickXlsx();
  await clickNamed('开始预检');
  await mounted.settle();
  nextFileConfirmMode = 'unknown_503';
  await clickNamed('确认导入');
  await mounted.settle();
  const firstConfirmKey = fileConfirmCalls.at(-1).request_key;
  const firstConfirmToken = fileConfirmCalls.at(-1).write_token;
  const readsBeforeRecheckFail = listReadCount;
  // 取消离开确认：+0 回读，旧预检与原未决键保留。
  allowLeave = false;
  await clickNamed('重新预检');
  await mounted.settle();
  assert.equal(listReadCount, readsBeforeRecheckFail, 'A11 格3: 取消重检离开确认必须 +0 次回读');
  assert(btnNamed('确认导入'), 'A11 格3: 取消重检保留旧预检');

  // 允许重检，第一次重检 500：旧预检撤下、原请求键保留可重放、页脚“重新预检”必须 disabled === false、选文件仍禁用。
  allowLeave = true;
  nextFilePreviewMode = 'fail_500';
  await clickNamed('重新预检');
  await mounted.settle();
  assert.equal(listReadCount, readsBeforeRecheckFail, 'A11 格3: 文件重预检 500 必须 +0 次回读');
  assert(!btnNamed('确认导入'), 'A11 格3: 文件重预检 500 必须撤下旧预检');
  assert.equal(btnNamed('更换文件').props.disabled, true, 'A11 格3: 未决导入期间更换文件按钮仍锁定');
  const footerRecheckBtn = btnNamed('重新预检');
  assert(footerRecheckBtn && footerRecheckBtn.props.disabled === false, 'A11 格3: 撤票后页脚重新预检按钮必须保持未禁用可点');
  const replayFileBtn = btnNamed('重试核对上次结果');
  assert(replayFileBtn && !replayFileBtn.props.disabled, 'A11 格3: 撤票后原键重放入口保持可用');

  // 再次点击页脚“重新预检”返回 200，并用 deferred 延迟列表回读：弃键一次、列表精确 +1、新预检留在弹窗可确认。
  nextFilePreviewMode = 'ok';
  const fileReloadGate = deferred();
  listGate = fileReloadGate;
  await clickNamed('重新预检');
  await mounted.settle();
  assert.equal(listReadCount, readsBeforeRecheckFail + 1, 'A11 格4: 文件重预检成功发布新预检立即触发精确 +1 次回读');
  assert(mounted.nodes.some(n => n.props && n.props['data-modal'] === '报工文件'), 'A11 格4: 回读在途文件弹窗保持打开');
  assert(btnNamed('确认导入') && !btnNamed('确认导入').props.disabled, 'A11 格4: 新预检留在弹窗且可确认');
  assert(!btnNamed('重试核对上次结果'), 'A11 格4: 发布新预检后原未决键已放弃');
  fileReloadGate.resolve();
  await mounted.settle();
  assert.equal(listReadCount, readsBeforeRecheckFail + 1, 'A11 格4: 延迟回读落地不重复请求列表');
  assert.equal(saveStatusText(), '已放弃上次未确认提交的重试，已刷新最新现场记录。', 'A11 格4: 重预检弃键回读成功展示放弃已刷新文案');
  allowLeave = true;
  await clickNamed('取消');
  await mounted.settle();
  assert(!mounted.nodes.some(n => n.props && n.props['data-modal'] === '报工文件'), 'A11 格4: 随后关闭文件弹窗');
  assert.equal(listReadCount, readsBeforeRecheckFail + 1, 'A11 格4: 已弃键后关窗必须 +0 不重复回读');

  // 格 4b：文件确认 503 -> 重检 500 撤票后点击真实“重试核对上次结果” -> 沿用原键与原票重放并确收刷新 +1。
  await clickNamed('报工文件');
  mounted.update();
  pickXlsx();
  await clickNamed('开始预检');
  await mounted.settle();
  nextFileConfirmMode = 'unknown_503';
  await clickNamed('确认导入');
  await mounted.settle();
  const replayKey = fileConfirmCalls.at(-1).request_key;
  const replayToken = fileConfirmCalls.at(-1).write_token;
  assert.notEqual(replayKey, firstConfirmKey, '新一轮导入确认使用独立新键');
  assert.notEqual(replayToken, firstConfirmToken, '新一轮导入预检交付新票');
  allowLeave = true;
  nextFilePreviewMode = 'fail_500';
  await clickNamed('重新预检');
  await mounted.settle();
  assert(!btnNamed('确认导入') && !btnNamed('重新预检').props.disabled, 'A11 格4b: 撤票后重新预检未禁用');
  const readsBeforeReplay = listReadCount;
  nextFileConfirmMode = 'ok';
  await clickNamed('重试核对上次结果');
  await mounted.settle();
  assert.equal(fileConfirmCalls.at(-1).request_key, replayKey, 'A11 格4b: 原键重放沿用冻结原 request_key');
  assert.equal(fileConfirmCalls.at(-1).write_token, replayToken, 'A11 格4b: 原键重放沿用冻结原 write_token');
  assert(!mounted.nodes.some(n => n.props && n.props['data-modal'] === '报工文件'), 'A11 格4b: 原键重放确收后单次结算自动关窗');
  assert.equal(listReadCount, readsBeforeReplay + 1, 'A11 格4b: 原键重放确收后刷新列表精确 +1');

  // 格 5：文件确认 503 -> 取消关窗 +0 -> 直接关文件窗确认放弃 +1（回读 503 仍显示放弃与刷新失败）。
  await clickNamed('报工文件');
  mounted.update();
  pickXlsx();
  await clickNamed('开始预检');
  await mounted.settle();
  nextFileConfirmMode = 'unknown_503';
  await clickNamed('确认导入');
  await mounted.settle();
  const readsBeforeDirectClose = listReadCount;
  allowLeave = false;
  await clickNamed('取消');
  await mounted.settle();
  assert(mounted.nodes.some(n => n.props && n.props['data-modal'] === '报工文件'), 'A11 格5: 取消关窗保持弹窗打开');
  assert.equal(listReadCount, readsBeforeDirectClose, 'A11 格5: 取消关窗必须 +0 回读');

  allowLeave = true;
  failListRead = true;
  await clickNamed('取消');
  await mounted.settle();
  assert(!mounted.nodes.some(n => n.props && n.props['data-modal'] === '报工文件'), 'A11 格5: 确认放弃后关闭文件弹窗');
  assert.equal(listReadCount, readsBeforeDirectClose + 1, 'A11 格5: 直接关文件窗确认放弃触发精确 +1 次回读');
  assert.equal(saveStatusText(), '已放弃上次未确认提交的重试，现场记录刷新失败。请刷新现场记录。', 'A11 格5: 关窗放弃回读 503 显示放弃与刷新失败提示');
  failListRead = false;
  await clickAria('刷新现场记录');
  await mounted.settle();

  // 格 6：真实 FieldVoidEditor 撤销确认 503 unconfirmed -> 重检 200 弃键触发延迟列表/详情回读 ->
  //       挂起期间表单保留但锁住、不能重复发确认 -> 回读完成为同一 report_ref + 同一 revision_ref ->
  //       恢复刚发布的第二次预检与未禁用“确认撤销这次报工” -> 点击确认发送第二次预检的新票与新幂等键。
  await clickRow('B-A11-1');
  await mounted.settle();
  // 格 2 切行时在 B-A11-1 留有暂存新建编辑，先关闭后再开启真实撤销编辑器。
  allowLeave = true;
  await lastEditorProps.onClose();
  await mounted.settle();
  const detailSection = () => mounted.nodes.find(n => n.type === 'section' && n.props.className === 'field-detail');
  const detailWriteEntries = ['新增本次报工', '现场实际甘特'].map(label => [label, () => btnNamed(label)])
    .concat(['补齐 R-A11-1', '更正 R-A11-1', '撤销 R-A11-1'].map(label => [label, () => btnAria(label)]));
  // 格 6 前置：没开编辑器时，列表重读与随后的详情换票重读挂起期间，详情沿用上一次读回（标 aria-busy）不闪断，
  //        但新增、补齐、更正、撤销报工与跳现场实际甘特一律禁用（写入依据只认这次读取的结果）；详情读回后恢复可点。
  {
    const lockListGate = deferred();
    const lockDetailGate = deferred();
    listGate = lockListGate;
    detailGate = lockDetailGate;
    await clickAria('刷新现场记录');
    await mounted.settle();
    for (const [label, find] of detailWriteEntries) {
      assert(find() && find().props.disabled === true, 'A11 格6前置: 列表重读期间禁用 ' + label);
    }
    const detailsBeforeLockListResolve = detailReadCount;
    lockListGate.resolve();
    await mounted.settle();
    assert.equal(detailReadCount, detailsBeforeLockListResolve + 1, 'A11 格6前置: 列表读回后详情按新读票重读');
    assert(detailSection() && detailSection().props['aria-busy'] === true, 'A11 格6前置: 详情重读挂起期间沿用上一次读回并标 aria-busy');
    assert(!text(mounted.tree).includes('正在读取逐次报工'), 'A11 格6前置: 同一工序换票重读不闪回“正在读取”占位');
    for (const [label, find] of detailWriteEntries) {
      assert(find() && find().props.disabled === true, 'A11 格6前置: 详情重读挂起期间不能基于旧读回发起 ' + label);
    }
    lockDetailGate.resolve();
    await mounted.settle();
    assert.equal(detailSection().props['aria-busy'], false, 'A11 格6前置: 详情读回后撤下 aria-busy');
    for (const [label, find] of detailWriteEntries) {
      assert(find() && find().props.disabled === false, 'A11 格6前置: 详情读回后恢复可点 ' + label);
    }
  }
  await clickAria('撤销 R-A11-1');
  mounted.update();
  const reasonBox = () => mounted.nodes.find(n => n.type === 'textarea' && n.props['aria-label'] === '撤销原因');
  const handlerBox = () => mounted.nodes.find(n => n.type === 'input' && n.props['aria-label'] === '经办人');
  const voidFormButton = label => {
    const formNode = mounted.nodes.find(n => n.type === 'form' && n.props['aria-label'] === '撤销这次报工');
    const inForm = [];
    const walk = node => {
      if (!node || typeof node !== 'object') return;
      if (Array.isArray(node)) { node.forEach(walk); return; }
      if (node.type === 'button' && text(node).trim() === label) inForm.push(node);
      walk(node.children);
    };
    walk(formNode);
    return inForm[0];
  };
  // 列表或详情重读期间（详情沿用上一次读回）：撤销表单保留、原因与经办人锁住、查看撤销影响禁用、确认按钮没有或禁用，
  // 不能基于旧读回写入；退出只走编辑器自带的“取消”（可点），不再另给“取消暂存编辑”。
  const assertVoidFormLockedWhileReading = (tag, { previewInFlight = false } = {}) => {
    assert(detailSection() && detailSection().props['aria-busy'] === true, `${tag}: 详情标 aria-busy`);
    assert(reasonBox() && handlerBox(), `${tag}: 撤销表单保留不隐藏`);
    assert.equal(reasonBox().props.disabled, true, `${tag}: 撤销原因锁住`);
    assert.equal(handlerBox().props.disabled, true, `${tag}: 经办人锁住`);
    const inspectBtn = voidFormButton('查看撤销影响') || voidFormButton('按最新报工重新查看撤销影响');
    assert(inspectBtn && inspectBtn.props.disabled === true, `${tag}: 查看撤销影响禁用`);
    const confirmBtn = btnNamed('确认撤销这次报工');
    assert(!confirmBtn || confirmBtn.props.disabled === true, `${tag}: 确认撤销按钮没有或禁用`);
    assert.equal(btnsNamed('取消暂存编辑').length, 0, `${tag}: 不另给“取消暂存编辑”`);
    const cancelBtn = voidFormButton('取消');
    assert(cancelBtn, `${tag}: 编辑器自带“取消”仍在`);
    // 撤销影响预检在途时“取消”由预检会话锁住（与重读无关）；预检不在途时重读期间照常可点。
    if (!previewInFlight) assert.equal(cancelBtn.props.disabled, false, `${tag}: 编辑器自带“取消”可点`);
  };
  assert(reasonBox() && handlerBox(), 'A11 格6: 真实 FieldVoidEditor 表单与输入项已挂载');
  reasonBox().props.onChange({ target: { value: '录错数量' } });
  mounted.update();
  await submitVoidForm('查看撤销影响');
  await mounted.settle();
  const firstVoidPreviewToken = ref(780 + voidPreviewSeq);
  assert(btnNamed('确认撤销这次报工') && !btnNamed('确认撤销这次报工').props.disabled, 'A11 格6: 首次撤销预检发布后可确认');

  nextVoidConfirmMode = 'unknown_503';
  const readsBeforeVoid503 = listReadCount;
  await clickNamed('确认撤销这次报工');
  await mounted.settle();
  const firstVoidConfirm = voidConfirmCalls.at(-1);
  assert.equal(firstVoidConfirm.write_token, firstVoidPreviewToken, 'A11 格6: 首次撤销确认携带首次预检票');
  assert.equal(listReadCount, readsBeforeVoid503, 'A11 格6: 撤销 503 未决不回读列表');
  assert.equal(reasonBox().props.disabled, true, 'A11 格6: 撤销未决期间原因输入锁定');
  assert.equal(handlerBox().props.disabled, true, 'A11 格6: 撤销未决期间经办人输入锁定');
  assert(btnNamed('重试核对上次结果') && !btnNamed('重试核对上次结果').props.disabled, 'A11 格6: 撤销未决期间保留原键重放入口');

  // 取消重检离开确认：+0 回读，保留未决态。
  allowLeave = false;
  await submitVoidForm('查看撤销影响');
  await mounted.settle();
  assert.equal(listReadCount, readsBeforeVoid503, 'A11 格6: 取消撤销重检必须 +0 回读');

  // 同意重检返回 200（can_confirm=true），列表与详情回读均使用 deferred 挂起。
  allowLeave = true;
  const voidListGate = deferred();
  const voidDetailGate = deferred();
  listGate = voidListGate;
  detailGate = voidDetailGate;
  await submitVoidForm('查看撤销影响');
  await mounted.settle();
  const secondVoidPreviewToken = ref(780 + voidPreviewSeq);
  assert.equal(listReadCount, readsBeforeVoid503 + 1, 'A11 格6: 撤销重检发布弃旧键触发精确 +1 次列表回读');
  // 列表回读挂起期间：详情沿用上一次读回不闪断，撤销表单保留但锁住，确认按钮禁用，不能重复发确认。
  assertVoidFormLockedWhileReading('A11 格6: 列表回读挂起期间');
  assert(btnNamed('确认撤销这次报工') && btnNamed('确认撤销这次报工').props.disabled === true, 'A11 格6: 列表回读挂起期间不可重复发确认');

  // 放行列表回读，详情回读仍在挂起：详情沿用上一次读回，撤销表单保留但锁住、不可确认；退出走编辑器自带“取消”，不另给“取消暂存编辑”。
  const detailsBeforeListResolve = detailReadCount;
  voidListGate.resolve();
  await mounted.settle();
  assert.equal(detailReadCount, detailsBeforeListResolve + 1, 'A11 格6: 列表回读完成后触发详情回读');
  assertVoidFormLockedWhileReading('A11 格6: 详情回读挂起期间');
  assert(btnNamed('确认撤销这次报工') && btnNamed('确认撤销这次报工').props.disabled === true, 'A11 格6: 详情回读挂起期间第二次预检仍在但确认按钮禁用');

  // 放行详情回读（同一 report_ref + 同一 revision_ref）：恢复第二次预检与未禁用“确认撤销这次报工”。
  voidDetailGate.resolve();
  await mounted.settle();
  assert.equal(listReadCount, readsBeforeVoid503 + 1, 'A11 格6: 详情落地后列表总回读仍精确 +1');
  assert.equal(reasonBox().props.value, '录错数量', 'A11 格6: 回读恢复后保住撤销原因');
  assert.equal(handlerBox().props.value, '王班长', 'A11 格6: 回读恢复后保住经办人');
  assert(mounted.nodes.some(n => n.type === 'section' && n.props['aria-label'] === '撤销影响'), 'A11 格6: 同修订回读恢复刚发布的第二次撤销预检');
  const confirmVoidBtn = btnNamed('确认撤销这次报工');
  assert(confirmVoidBtn && confirmVoidBtn.props.disabled === false, 'A11 格6: 同修订回读恢复未禁用的确认撤销这次报工按钮');

  // 点击确认：发送第二次预检交付的新票与新幂等键。
  const readsBeforeSecondVoidCommit = listReadCount;
  await clickNamed('确认撤销这次报工');
  await flushTimers();
  const secondVoidConfirm = voidConfirmCalls.at(-1);
  assert.notEqual(secondVoidConfirm.request_key, firstVoidConfirm.request_key, 'A11 格6: 弃键后新确认必须使用新幂等键');
  assert.equal(secondVoidConfirm.write_token, secondVoidPreviewToken, 'A11 格6: 新确认必须发送第二次预检交付的新票');
  assert.equal(secondVoidConfirm.input.original_revision_ref, rev1, 'A11 格6: 新确认绑定当前未变修订');
  assert.equal(secondVoidConfirm.input.reason, '录错数量');
  assert.equal(secondVoidConfirm.input.declared_operator, '王班长');
  assert.equal(listReadCount, readsBeforeSecondVoidCommit + 1, 'A11 格6: 撤销确收后刷新列表');
  assert.equal(saveStatusText(), '已撤销报工，已刷新现场记录。', 'A11 格6: 撤销确收后展示已撤销报工状态');

  // 格 7（对照 + 四格交错）：撤销确认 503 unconfirmed -> 重检 200 弃键触发延迟回读 -> 回读完成发现同一报工已换 revision_ref ->
  // 立即撤掉 R1 旧预检票、保住撤销原因与经办人草稿、按钮变为“按最新报工重新查看撤销影响” ->
  // 发起 R2 预检（在途挂起）时点击真实可点的工具栏「刷新现场记录」，覆盖 [预检先回, 详情先回] × [详情读回 R2, 详情读回 R3] 四格正交。
  for (const { first, targetStage, reportRef, reportNo, rev2: caseRev2, rev3: caseRev3 } of grid7Cases) {
    const targetRev = targetStage === 'r2' ? caseRev2 : caseRev3;
    const targetLabel = targetStage === 'r2' ? 'R2' : 'R3';
    const tag = `A11 格7(${first === 'preview' ? '预检先回' : '详情先回'}×读回${targetLabel})`;
    await clickAria(`撤销 ${reportNo}`);
    mounted.update();
    reasonBox().props.onChange({ target: { value: '误录重复' } });
    mounted.update();
    handlerBox().props.onChange({ target: { value: '李班长' } });
    mounted.update();
    await submitVoidForm('查看撤销影响');
    await mounted.settle();
    nextVoidConfirmMode = 'unknown_503';
    await clickNamed('确认撤销这次报工');
    await mounted.settle();
    const priorConfirmKey = voidConfirmCalls.at(-1).request_key;

    const readsBeforeRevChange = listReadCount;
    allowLeave = true;
    const revListGate = deferred();
    const revDetailGate = deferred();
    listGate = revListGate;
    detailGate = revDetailGate;
    await submitVoidForm('查看撤销影响');
    await mounted.settle();
    assert.equal(listReadCount, readsBeforeRevChange + 1, `${tag}: 换修订对照触发精确 +1 次弃键列表回读`);
    assertVoidFormLockedWhileReading(`${tag}: 弃键列表回读挂起期间`);
    assert(btnNamed('确认撤销这次报工') && btnNamed('确认撤销这次报工').props.disabled === true, `${tag}: 回读挂起期间不能发起确认`);
    // 模拟服务端该报工已被他人更正为 R2。
    replaceReport(reportRef, reportNo, caseRev2, 'z'.repeat(32));
    revListGate.resolve();
    await mounted.settle();
    assertVoidFormLockedWhileReading(`${tag}: 弃键后详情回读挂起期间`);
    revDetailGate.resolve();
    await mounted.settle();

    assert(!btnNamed('确认撤销这次报工'), `${tag}: 同一报工已换 revision_ref 必须立即撤掉旧预检票与确认按钮`);
    assert(!mounted.nodes.some(n => n.type === 'section' && n.props['aria-label'] === '撤销影响'), `${tag}: 换修订后立即撤掉旧撤销影响`);
    assert(text(mounted.tree).includes('原报工已有更新'), `${tag}: 换修订后提示原报工已有更新`);
    assert.equal(reasonBox().props.value, '误录重复', `${tag}: 换修订撤票必须保住已填撤销原因草稿`);
    assert.equal(handlerBox().props.value, '李班长', `${tag}: 换修订撤票必须保住已填经办人草稿`);
    assert.equal(reasonBox().props.disabled, false, `${tag}: 弃键换修订后原因输入框解除锁定`);
    assert.equal(handlerBox().props.disabled, false, `${tag}: 弃键换修订后经办人输入框解除锁定`);
    const recheckRevBtn = btnNamed('按最新报工重新查看撤销影响');
    assert(recheckRevBtn && recheckRevBtn.props.disabled === false, `${tag}: 按钮变为未禁用的“按最新报工重新查看撤销影响”`);

    // 发起 R2 预检并挂起，在途期间点击真实可点的工具栏「刷新现场记录」按钮。
    const previewsBeforeR2 = voidPreviewCalls.length;
    const r2PreviewGate = deferred();
    voidPreviewGate = r2PreviewGate;
    await submitVoidForm('按最新报工重新查看撤销影响');
    await mounted.settle();
    assert.equal(voidPreviewCalls.length, previewsBeforeR2 + 1, `${tag}: 发起 1 次 R2 撤销预检`);
    assert.equal(voidPreviewCalls.at(-1).original_revision_ref, caseRev2, `${tag}: 重新查看撤销影响按最新 revision_ref 发起`);
    assert.equal(voidPreviewCalls.at(-1).reason, '误录重复', `${tag}: 重新查看携带保留的撤销原因`);
    assert.equal(voidPreviewCalls.at(-1).declared_operator, '李班长', `${tag}: 重新查看携带保留的经办人`);
    const r2Signal = lastVoidPreviewSignal;
    assert(r2Signal && r2Signal.aborted === false, `${tag}: R2 预检请求在途未中止`);

    const toolbarListGate = deferred();
    const toolbarDetailGate = deferred();
    listGate = toolbarListGate;
    detailGate = toolbarDetailGate;
    await clickAria('刷新现场记录');
    await mounted.settle();
    assertVoidFormLockedWhileReading(`${tag}: 工具栏刷新的列表回读期间`, { previewInFlight: true });
    assert(!btnNamed('确认撤销这次报工'), `${tag}: 工具栏刷新的列表回读期间 R2 预检未回，没有确认按钮`);

    if (targetStage === 'r3') replaceReport(reportRef, reportNo, caseRev3, 'k'.repeat(32));
    toolbarListGate.resolve();
    await mounted.settle();
    assertVoidFormLockedWhileReading(`${tag}: 仅列表回来、详情未回时`, { previewInFlight: true });
    assert(!btnNamed('确认撤销这次报工'), `${tag}: 仅列表回来、详情未回时 R2 预检未回，没有确认按钮`);

    if (first === 'preview') {
      r2PreviewGate.resolve();
      await mounted.settle();
      assertVoidFormLockedWhileReading(`${tag}: 空窗内 R2 预检先回`);
      assert(btnNamed('确认撤销这次报工') && btnNamed('确认撤销这次报工').props.disabled === true, `${tag}: 空窗内 R2 预检先回照常发布，但详情未读回前确认按钮禁用`);
      toolbarDetailGate.resolve();
      await mounted.settle();
    } else {
      toolbarDetailGate.resolve();
      await mounted.settle();
      if (targetStage === 'r2') {
        assert.equal(r2Signal.aborted, false, `${tag}: 详情读回同 R2 时原在途 R2 预检请求不得被中止`);
      }
      r2PreviewGate.resolve();
      await mounted.settle();
    }

    assert.equal(voidPreviewCalls.length, previewsBeforeR2 + 1, `${tag}: 工具栏刷新交错期间只发 1 次 R2 预检`);
    assert.equal(reasonBox().props.value, '误录重复', `${tag}: 刷新落地后完整保留撤销原因草稿`);
    assert.equal(handlerBox().props.value, '李班长', `${tag}: 刷新落地后完整保留经办人草稿`);

    if (targetStage === 'r2') {
      assert(mounted.nodes.some(n => n.type === 'section' && n.props['aria-label'] === '撤销影响'), `${tag}: 读回同 R2 恢复撤销影响区`);
    } else {
      assert(!btnNamed('确认撤销这次报工'), `${tag}: 读回 R3 撤下/丢弃 R2 旧票并隐藏确认按钮`);
      assert(!mounted.nodes.some(n => n.type === 'section' && n.props['aria-label'] === '撤销影响'), `${tag}: 读回 R3 隐藏旧撤销影响区`);
      assert(text(mounted.tree).includes('原报工已有更新'), `${tag}: 读回 R3 提示原报工已有更新`);
      const recheckR3Btn = btnNamed('按最新报工重新查看撤销影响');
      assert(recheckR3Btn && recheckR3Btn.props.disabled === false, `${tag}: 读回 R3 允许按最新报工重新查看撤销影响`);
      await submitVoidForm('按最新报工重新查看撤销影响');
      await mounted.settle();
      assert.equal(voidPreviewCalls.length, previewsBeforeR2 + 2, `${tag}: 按 R3 重检发出第 2 次预检`);
      assert.equal(voidPreviewCalls.at(-1).original_revision_ref, caseRev3, `${tag}: R3 重检携带 R3 修订`);
    }
    const confirmTargetBtn = btnNamed('确认撤销这次报工');
    assert(confirmTargetBtn && confirmTargetBtn.props.disabled === false, `${tag}: ${targetStage === 'r2' ? '读回同 R2' : 'R3 重检后'}恢复未禁用的确认撤销这次报工按钮`);
    const expectedToken = ref(780 + voidPreviewSeq);
    const confirmsBefore = voidConfirmCalls.length;
    await clickNamed('确认撤销这次报工');
    await flushTimers();
    const finalConfirm = voidConfirmCalls.at(-1);
    assert.equal(voidConfirmCalls.length, confirmsBefore + 1, `${tag}: 提交 1 次 ${targetLabel} 撤销确认`);
    assert.equal(finalConfirm.report_ref, reportRef, `${tag}: 提交绑定本格独立报工单`);
    assert.equal(finalConfirm.write_token, expectedToken, `${tag}: 提交携带该次 ${targetLabel} 预检返回票`);
    assert.equal(finalConfirm.input.original_revision_ref, targetRev, `${tag}: 提交携带 ${targetLabel} 修订`);
    assert.equal(finalConfirm.input.reason, '误录重复', `${tag}: 提交携带保留的原因`);
    assert.equal(finalConfirm.input.declared_operator, '李班长', `${tag}: 提交携带保留的经办人`);
    assert.notEqual(finalConfirm.request_key, priorConfirmKey, `${tag}: 使用新幂等键`);
  }

  unsub();
  mounted.unmount();
}

function testActualGanttModelFrozenSegmentAndDiamonds() {
  const files = [
    'shared/contract/kit.js', 'shared/hours.js', 'WorkbenchFormat.js', 'WorkbenchTerms.js',
    'FieldContract.js', 'PointContract.js', 'PointGanttModel.js', 'PlanGanttModel.js',
    'GanttGraph.js', 'ActualGanttModel.js',
  ];
  const map = compileMap(files);
  const ctx = vm.createContext({ console, Math, Number, String, Boolean, Array, Object, JSON, Set, Map, Date, RegExp });
  ctx.window = ctx;
  const stubs = {
    'RunGenerationContract.js': { objectiveLabel: String },
    'GanttPresentation.js': { isBarPaintedInViewport: () => true },
  };
  for (const name of files) {
    if (ctx.__wbRuntime) { for (const [k, v] of Object.entries(stubs)) ctx.__wbRuntime.setStub(k, v); }
    vm.runInContext(map.get(name), ctx, { filename: name });
    for (const [k, v] of Object.entries(stubs)) ctx.__wbRuntime.setStub(k, v);
  }
  const Model = ctx.__wbRuntime.getModule('ActualGanttModel.js').default;
  const GanttGraph = ctx.__wbRuntime.getModule('GanttGraph.js').default;
  const m1 = ref(801), o1 = ref(802), tOpen = ref(810), opOpen = ref(811), rOpen = ref(812);
  const tPoint = ref(820), opPoint = ref(821);
  const data = {
    axis_span: { start: '2026-12-05T07:00:00', end: '2026-12-05T15:00:00' },
    resources: [
      { kind: 'machine', ref: m1, business_code: 'M1', label: '车床M1' },
      { kind: 'operator', ref: o1, business_code: 'O1', label: '张三' },
    ],
    items: [
      {
        task: { source: 'internal',
          task_ref: tOpen, operation_ref: opOpen, batch_id: 'B-OPEN', sequence: 10, process_label: '车削',
          piece_id: null, quantity: 4, batch_quantity: 4, quantity_reason: null,
          machine_ref: m1, operator_ref: o1, start: '2026-12-05T08:00:00', end: '2026-12-05T11:00:00',
          event_kind: 'interval', duration_seconds: 10800, occupies_resources: true,
        },
        execution: {
          execution_state: 'started', data_quality: 'incomplete',
          known_completed_quantity: 0, unknown_record_count: 1, remaining_quantity: null,
          confirmed_finish: null, completion_basis: null,
          data_gaps: [{
            code: 'report_fields_missing',
            message: '这条逐次报工还有必填项没填，系统按记录不完整处理，请补齐。',
            report_ref: rOpen,
            fields: ['actual_end', 'completed_quantity', 'effective_processing_hours'],
          }],
          reports: [{
            report_ref: rOpen, report_no: 'R-OPEN',
            actual_start: '2026-12-05T08:00:00', actual_end: null,
            completed_quantity: null, effective_processing_hours: null, effective_processing_hours_exact: null,
            actual_machine_ref: m1, actual_operator_ref: o1, remark: '',
          }],
        },
        deviation: {
          state: 'available', as_of: '2026-12-05T13:00:00',
          finish_deviation_minutes: null, elapsed_since_planned_minutes: 120,
          due: true, complete: false, unclosed: true, late_open: true, finish_late: false,
        },
      },
      {
        task: { source: 'internal',
          task_ref: tPoint, operation_ref: opPoint, batch_id: 'B-POINT', sequence: 10, process_label: '检验',
          piece_id: null, quantity: 4, batch_quantity: 4, quantity_reason: null,
          machine_ref: null, operator_ref: null, start: '2026-12-05T12:00:00', end: '2026-12-05T12:00:00',
          event_kind: 'point', duration_seconds: 0, occupies_resources: false,
        },
        execution: {
          execution_state: 'unreported', data_quality: 'incomplete',
          known_completed_quantity: 0, unknown_record_count: 0, remaining_quantity: 4,
          confirmed_finish: null, completion_basis: null, data_gaps: [], reports: [],
        },
        deviation: {
          state: 'available', as_of: '2026-12-05T13:00:00',
          finish_deviation_minutes: null, elapsed_since_planned_minutes: 60,
          due: true, complete: false, unclosed: true, late_open: true, finish_late: false,
        },
      },
    ],
  };
  const prepared = Model.prepare(data, '2026-12-05T13:00:00');
  const grouped = Model.groupPrepared(prepared, 'batch');
  const selected = Model.selectPrepared(grouped, { query: '', late: 'all', feedback: 'all', onlySelected: false, selected: null });
  const layout = Model.layoutPrepared(selected, {});

  // 1. 实时开放报工保持菱形标记（kind='point'）与“报工开工时刻 · 结束未填写”悬停文案；零工时计划保持 plan-point 菱形。
  //    同时核验：资源名称按编码·名称消歧；remaining_quantity === null 不生成假余段行，仅已知正余量生成 64px 余段行。
  assert.equal(prepared.labels.get(m1), 'M1 · 车床M1', 'ActualGanttModel.prepare labels 复用 WorkbenchFormat.resourceLabel 消歧设备');
  assert.equal(prepared.labels.get(o1), 'O1 · 张三', 'ActualGanttModel.prepare labels 复用 WorkbenchFormat.resourceLabel 消歧人员');
  for (const query of ['M1', '车床M1', 'M1 · 车床M1', 'O1', '张三', 'O1 · 张三']) {
    const found = Model.selectPrepared(grouped, { query, late: 'all', feedback: 'all', onlySelected: false, selected: null }).items;
    assert.deepEqual(Array.from(found, item => item.task.task_ref), [tOpen], '本地搜索覆盖编码/原名/展示名：' + query);
  }
  const openRows = layout.rows.filter(r => r.item && r.item.task.task_ref === tOpen);
  assert.deepEqual(Array.from(openRows, r => [r.kind, r.height]), [['actual', 88]], 'remaining_quantity === null 绝不生成假余段行');
  const pointRows = layout.rows.filter(r => r.item && r.item.task.task_ref === tPoint);
  assert.deepEqual(Array.from(pointRows, r => [r.kind, r.height]), [['actual', 88], ['remaining', 64]], '已知正余量生成 64px 余段行');
  const openFact = prepared.taskIndex.get(tOpen);
  assert.equal(openFact.reports[0].mark.kind, 'point', '实时开放报工保持菱形点标记');
  assert(Model.markTitle(openFact.reports[0].mark, openFact.item, prepared.labels).startsWith('报工开工时刻 · 结束未填写'));
  const pointFact = prepared.taskIndex.get(tPoint);
  assert.equal(pointFact.baseline.kind, 'plan-point', '零工时计划保持 plan-point 菱形标记');
  assert(Model.markTitle(pointFact.baseline, pointFact.item, prepared.labels).startsWith('原计划 · 零工时工序'));

  // 2. 冻结历史段（08:00–10:00 正时长）走矩形段锚框（height=38），不落入菱形高度 14；实时 related 锚与计划点关键链仍走菱形高度 14。
  const graph = GanttGraph.create({
    nodes: [
      {
        task_ref: tOpen, operation_ref: opOpen, batch_id: 'B-OPEN', piece_id: null, sequence: 10,
        basis_kind: 'planned', start: '2026-12-05T08:00:00', end: '2026-12-05T11:00:00',
        predecessor_operation_refs: [],
        segments: [{ report_ref: rOpen, start: '2026-12-05T08:00:00', end: '2026-12-05T10:00:00', machine_ref: m1, operator_ref: o1 }],
      },
      {
        task_ref: tPoint, operation_ref: opPoint, batch_id: 'B-POINT', piece_id: null, sequence: 10,
        basis_kind: 'planned', start: '2026-12-05T12:00:00', end: '2026-12-05T12:00:00',
        predecessor_operation_refs: [],
      },
    ],
    critical_task_refs: [tOpen, tPoint],
    critical_edges: [],
  });
  const locs = Model.graphLocations(layout, graph);
  const openLoc = locs.get(tOpen);
  assert.equal(openLoc.in.markBottom - openLoc.in.markTop, 14, '实时开放报工 related 锚点保持 14px 菱形');
  assert.equal(openLoc.in.start, openLoc.in.end);
  assert.equal(openLoc.criticalIn.markBottom - openLoc.criticalIn.markTop, 38, '冻结历史段 critical 锚点走 38px 正时长条');
  assert(openLoc.criticalIn.end > openLoc.criticalIn.start, '冻结历史段 critical 锚点区间恒为正时长');
  const pointLoc = locs.get(tPoint);
  assert.equal(pointLoc.criticalIn.markBottom - pointLoc.criticalIn.markTop, 14, '零时长计划点关键链保持 14px 菱形');
  assert.equal(pointLoc.criticalIn, pointLoc.criticalOut);
}

async function testFieldWorkspaceVersionLifecycleAndDraftReset() {
  const files = [
    'shared/contract/kit.js',
    'shared/network/transport.js',
    'shared/session/query.js',
    'shared/session/command-session.js',
    'shared/session/write-basis.js',
    'shared/session/subject-lifecycle.js',
    'resource-api.js',
    'WorkbenchGuards.js',
    'WorkbenchFormat.js',
    'WorkbenchDatePickerModel.js',
    'WorkbenchHandlerMemory.js',
    'WorkbenchTerms.js',
    'FieldContract.js',
    'FieldAPI.js',
    'FieldFilters.jsx',
    'FieldDetail.jsx',
    'FieldWorkspace.jsx',
  ];
  const map = compileMap(files);
  const ctx = vm.createContext({
    console, Math, Number, String, Boolean, Array, Object, JSON, Set, Map, Date, RegExp, URL, URLSearchParams, FormData, AbortController, DOMException, Promise,
    setTimeout, clearTimeout,
    localStorage: { getItem: () => null, setItem() {} },
    addEventListener() {}, removeEventListener() {},
    ResizeObserver: class { observe() {} disconnect() {} },
    innerWidth: 1280, innerHeight: 800,
    crypto: makeDistinctCrypto(),
  });
  ctx.window = ctx;
  const { React, host } = makeReact(ctx);
  const planV1 = ref(501), planV2 = ref(502), planV3 = ref(503), planV4 = ref(504);
  const opA = ref(511), opB = ref(512);
  const taskV1A = ref(521), taskV2A = ref(522), taskV3A = ref(523), taskV3B = ref(524), taskV4A = ref(525);
  const makeTask = (taskRef, planRef, operationRef, batchId) => ({
    task_ref: taskRef, plan_ref: planRef, operation_ref: operationRef,
    batch_id: batchId, part_name: '主轴', operation_label: '10 车削', piece_id: null,
    source: 'internal', batch_pinned: false,
    quantity: 10, batch_quantity: 10, quantity_reason: null,
    planned_machine_label: 'M1', planned_operator_label: '张三',
    planned_start: '2026-12-05T08:00:00', planned_end: '2026-12-05T12:00:00',
    execution: {
      execution_state: 'started', data_quality: 'complete',
      known_completed_quantity: 0, remaining_quantity: 10, unknown_record_count: 0,
      data_gaps: [], reports: [], voided_reports: [],
      open_pause: null, finish_estimate: null, closed_out_maintenance: false,
      write_context: { write_token: 'w'.repeat(32), capabilities: { create: true }, blocked_reasons: [] },
    },
  });
  const planByVersion = {
    1: { plan_ref: planV1, version: 1, display_name: '正式计划 v1', tasks: [makeTask(taskV1A, planV1, opA, 'B2')] },
    2: { plan_ref: planV2, version: 2, display_name: '正式计划 v2', tasks: [makeTask(taskV2A, planV2, opA, 'B2')] },
    3: { plan_ref: planV3, version: 3, display_name: '正式计划 v3', tasks: [makeTask(taskV3A, planV3, opA, 'B2'), makeTask(taskV3B, planV3, opB, 'B3')] },
    4: { plan_ref: planV4, version: 4, display_name: '正式计划 v4', tasks: [makeTask(taskV4A, planV4, opA, 'B2')] },
  };
  const byPlanRef = Object.fromEntries(Object.values(planByVersion).map(item => [item.plan_ref, item]));
  let latestVersion = 1;
  const latestPlan = () => planByVersion[latestVersion];
  const viewCalls = [];
  const detailCalls = [];
  const correctCalls = [];
  const snapshots = [];
  const issuedTokens = new Map();
  let lastTableProps = null, lastEditorProps = null;
  let seq = 0;
  browser(ctx, routeFetch({
    'POST /api/workbench/v1/execution/tasks': call => {
      viewCalls.push(JSON.parse(JSON.stringify(call.body)));
      const target = call.body.plan_ref ? byPlanRef[call.body.plan_ref] : latestPlan();
      const isCurrent = target.plan_ref === latestPlan().plan_ref;
      const scopeOut = { ...call.body, plan_ref: target.plan_ref };
      delete scopeOut.page; delete scopeOut.size; delete scopeOut.check_task_ref; delete scopeOut.snapshot_ref;
      delete scopeOut.task_ref; delete scopeOut.operation_ref;
      const closedOut = isCurrent && call.body.query === 'B-CLOSED'
        ? [{ batch_id: 'B-CLOSED', last_version: 1, last_plan_ref: planV1 }]
        : [];
      const size = Number(call.body.size) || 20;
      const total = target.tasks.length;
      const pages = Math.max(1, Math.ceil(total / size));
      let pageNumber = Number(call.body.page) || 1;
      if (call.body.page === undefined) {
        const locateIndex = call.body.task_ref
          ? target.tasks.findIndex(t => t.task_ref === call.body.task_ref)
          : call.body.operation_ref
            ? target.tasks.findIndex(t => t.operation_ref === call.body.operation_ref)
            : call.body.check_task_ref
              ? target.tasks.findIndex(t => t.task_ref === call.body.check_task_ref)
              : -1;
        if (locateIndex >= 0) pageNumber = Math.floor(locateIndex / size) + 1;
      }
      pageNumber = Math.min(Math.max(1, pageNumber), pages);
      const pageTasks = target.tasks.slice((pageNumber - 1) * size, pageNumber * size);
      const checked = call.body.check_task_ref
        ? { task_ref: call.body.check_task_ref, in_scope: target.tasks.some(t => t.task_ref === call.body.check_task_ref) }
        : undefined;
      const token = ('s' + String(++seq)).padEnd(32, '0');
      issuedTokens.set(token, { planRef: target.plan_ref, archived: !isCurrent, issuedAtVersion: latestVersion });
      return json(envelope({
        plan: { plan_ref: target.plan_ref, display_name: target.display_name, is_current_official: isCurrent, version: target.version },
        scope: scopeOut,
        tasks: pageTasks,
        page: { number: pageNumber, size, total, pages },
        summary: { tasks: total, state_scope_tasks: total, state_counts: {}, effective_processing_hours: 0, unknown_hour_reports: 0 },
        closed_out_batches: closedOut,
        ...(checked ? { checked_task: checked } : {}),
      }, { snapshot_ref: token }));
    },
    'POST /api/workbench/v1/execution/reports/*/correct': call => {
      correctCalls.push({ path: call.path, body: JSON.parse(JSON.stringify(call.body)) });
      return json({ ...envelope({ machine_permissions_added: [] }), committed: true, result: 'committed', receipt_ref: 'c'.repeat(32) });
    },
    'POST /api/workbench/v1/execution/tasks/*': call => {
      const targetRef = call.path.split('/').at(-1);
      const target = call.body.plan_ref ? byPlanRef[call.body.plan_ref] : latestPlan();
      const token = call.body.snapshot_ref;
      const tokenMeta = issuedTokens.get(token);
      if (!tokenMeta || tokenMeta.planRef !== target.plan_ref || (!tokenMeta.archived && tokenMeta.issuedAtVersion !== latestVersion)) {
        detailCalls.push({ taskRef: targetRef, planRef: call.body.plan_ref, snapshotRef: token, status: 409 });
        return json(failure('snapshot_stale', '当前页面数据已过时，请刷新后重试。'), 409);
      }
      const task = target.tasks.find(item => item.task_ref === targetRef);
      if (!task) {
        detailCalls.push({ taskRef: targetRef, planRef: call.body.plan_ref, snapshotRef: token, status: 404 });
        return json(failure('entity_not_found', '找不到任务'), 404);
      }
      detailCalls.push({ taskRef: targetRef, planRef: call.body.plan_ref, snapshotRef: token, status: 200 });
      return json(envelope({ task }, { snapshot_ref: token }));
    },
  }));
  const runtimeStubs = {
    'FieldControls.jsx': {
      Button: ({ children, ...props }) => React.createElement('button', { type: 'button', ...props }, children),
      ErrorBox: ({ error }) => error ? React.createElement('div', { role: 'alert' }, error.message) : null,
      Feedback: () => null,
      Issues: () => null,
      State: ({ value }) => React.createElement('span', {}, value),
    },
    'WorkbenchCaption.jsx': { default: { useCaption() {} } },
    'WorkbenchPageContext.jsx': { default: { useSnapshot(value, ready) { if (ready && value) snapshots.push(JSON.parse(JSON.stringify(value))); }, usePageLocate: () => ({ unlockSidebar() {}, scrollRestored: true, locateBoard: false, consumeLocateBoard() {} }) } },
    'WorkbenchControls.jsx': { default: { usePrintLayout: () => false } },
    'GanttPresentation.js': { default: { axis: () => ({ ticks: [] }), taskLines: () => ({ primary: '', secondary: '' }) } },
    'GanttPresentationUI.jsx': { default: { Axis: () => null } },
    'PointContract.js': { default: { isPoint: () => false } },
    'PointGanttModel.js': { default: { instant: v => Date.parse(v + 'Z'), bounds: (s, e) => ({ start: s, end: e }) } },
    'PointGantt.jsx': { default: { Marker: 'marker' } },
    'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
    'FieldDraftModel.js': { default: { continuation: () => '' } },
    'FieldTable.jsx': { default: props => { lastTableProps = props; return null; } },
    'ResourceControls.jsx': { Pager: () => null, EmptyState: () => null },
    'FieldVoidEditor.jsx': { default: () => null },
    'FieldEditor.jsx': { default: props => { lastEditorProps = props; return React.createElement('div', { 'data-field-editor': props.task.task_ref }); } },
    'FieldFiles.jsx': { default: () => null },
    'RunGenerationContract.js': { objectiveLabel: String },
  };
  for (const name of files) {
    if (ctx.__wbRuntime) { for (const [k, v] of Object.entries(runtimeStubs)) ctx.__wbRuntime.setStub(k, v); }
    vm.runInContext(map.get(name), ctx, { filename: name });
    for (const [k, v] of Object.entries(runtimeStubs)) ctx.__wbRuntime.setStub(k, v);
  }
  const { FieldWorkspace } = ctx.__wbRuntime.getModule('FieldWorkspace.jsx');
  const WorkbenchGuards = ctx.__wbRuntime.getModule('WorkbenchGuards.js').default;
  let nextPromptDecision = true;
  const prompts = [];
  const unsub = WorkbenchGuards.subscribe(prompt => {
    if (!prompt) return;
    prompts.push(prompt);
    WorkbenchGuards.resolvePrompt(prompt.id, nextPromptDecision);
  });

  // 1. 跟随最新态挂载：不反写 plan_ref / task_ref 到页面记忆，不展示历史徽章或“跟随最新正式计划”。
  const mounted = host.mount(FieldWorkspace, { initialContext: {}, onNavigate() {} });
  await mounted.settle();
  const searchInput = () => mounted.nodes.find(n => n.type === 'input' && n.props['aria-label'] === '搜索批次或工序');
  const filterForm = () => mounted.nodes.find(n => n.type === 'form' && n.props.className === 'field-filters');
  const submitFilter = async query => {
    searchInput().props.onChange({ target: { value: query } });
    mounted.update();
    filterForm().props.onSubmit({ preventDefault() {} });
    await mounted.settle();
  };
  assert.equal(viewCalls.at(-1).plan_ref, undefined, '跟随态首次读取省略 plan_ref');
  assert.equal(snapshots.at(-1).plan_ref, undefined, '跟随态页面记忆不写入顶层 plan_ref');
  assert.equal(snapshots.at(-1).scope.plan_ref, undefined, '跟随态页面记忆不写入 scope.plan_ref');
  assert.equal(snapshots.at(-1).task_ref, undefined, '跟随态页面记忆不写入版本专属 task_ref');
  assert(!mounted.nodes.some(n => n.props && n.props['data-field-action'] === 'follow-latest'), '跟随最新态不显示跟随最新正式计划按钮');

  // 真实 FieldFilters 输入未提交搜索词后点开/收起工序行：viewScope 引用稳定，未提交输入不被清空。
  searchInput().props.onChange({ target: { value: '未提交搜索词' } });
  mounted.update();
  assert.equal(searchInput().props.value, '未提交搜索词');
  await lastTableProps.onOpen(taskV1A);
  await mounted.settle();
  assert.equal(searchInput().props.value, '未提交搜索词', '跟随态打开工序行不得清空 FieldFilters 未提交搜索词');
  assert.equal(snapshots.at(-1).operation_ref, opA, '跟随态页面记忆保留永久 operation_ref');
  assert.equal(snapshots.at(-1).task_ref, undefined, '跟随态打开任务也不写入版本专属 task_ref');
  await submitFilter('B2');
  assert.equal(viewCalls.at(-1).plan_ref, undefined, '跟随态应用筛选不反写 plan_ref');
  assert.equal(viewCalls.at(-1).query, 'B2');

  // 2. 无脏草稿时发布 v2，页内点刷新自动跟随到 v2 并按永久 operation_ref 续开新版 task_ref，0 次离开确认。
  await lastTableProps.onOpen(taskV1A);
  await mounted.settle();
  latestVersion = 2;
  mounted.nodes.find(n => n.props && n.props['aria-label'] === '刷新现场记录').props.onClick();
  await mounted.settle();
  assert.equal(prompts.length, 0, '无脏草稿跨版刷新不弹离开确认');
  assert.equal(viewCalls.at(-1).plan_ref, undefined, '跨版刷新仍省略 plan_ref');
  assert.equal(viewCalls.at(-1).query, 'B2', '跨版刷新保留独立筛选');
  assert.equal(lastTableProps.opened, taskV2A, '跨版刷新按永久 operation_ref 自动映射到新版 task_ref');
  assert.equal(snapshots.at(-1).plan_ref, undefined, '升版后页面记忆仍保持跟随态');

  // 3. 跟随态下有脏草稿时发布 v3，点击刷新弹一次确认：
  // 3a) 用户取消 -> 原 v2 转为固定态并重读 v2 拿到新归档 snapshot_ref，真实 FieldDetail 返 200 保住编辑器与草稿不闪退。
  const v2LiveToken = detailCalls.at(-1).snapshotRef;
  mounted.nodes.find(n => n.type === 'button' && text(n).trim() === '新增本次报工').props.onClick();
  await mounted.settle();
  lastEditorProps.onDraft({ dirty: true, draft: { completed_quantity: '4' } });
  await mounted.settle();
  assert.equal(WorkbenchGuards.hasDirty(), true);
  latestVersion = 3;
  nextPromptDecision = false;
  const detailsBeforeCancel = detailCalls.length;
  mounted.nodes.find(n => n.props && n.props['aria-label'] === '刷新现场记录').props.onClick();
  await mounted.settle();
  assert.equal(prompts.length, 1, '脏草稿跨版刷新只弹一次离开确认');
  assert.equal(viewCalls.at(-1).plan_ref, planV2, '取消跨版升级后按原版 plan_ref 重读归档读票');
  assert.equal(viewCalls.at(-1).check_task_ref, taskV2A, '取消跨版升级重读同时核对当前打开任务范围');
  const archivedDetailCall = detailCalls.at(-1);
  assert(detailCalls.length > detailsBeforeCancel, '取消跨版升级后真实 FieldDetail 使用新归档读票重读详情');
  assert.notEqual(archivedDetailCall.snapshotRef, v2LiveToken, '新归档读票不同于已失效的原当前版读票');
  assert.equal(archivedDetailCall.status, 200, '真实 FieldDetail 使用归档读票返回 200 而非 409 snapshot_stale');
  assert(mounted.nodes.some(n => n.props && n.props['data-field-editor'] === taskV2A), '真实 FieldDetail 保住编辑器挂载不闪退');
  assert.equal(lastEditorProps.retained.draft.completed_quantity, '4', '真实 FieldDetail 保住未保存草稿内容');
  assert(!mounted.nodes.some(n => n.props && n.props.role === 'alert'), '取消跨版升级后无 409 报错横幅');
  assert.equal(WorkbenchGuards.hasDirty(), true, '用户取消后原版脏草稿与守卫完好保留');
  assert.equal(lastTableProps.opened, taskV2A, '用户取消后保留原版打开任务');
  assert(mounted.nodes.some(n => n.props && n.props['data-field-plan-status'] === 'historical' && text(n).includes('历史版本 v2')), '取消后页头展示历史版本 v2');
  const followBtnAfterCancel = mounted.nodes.find(n => n.props && n.props['data-field-action'] === 'follow-latest');
  assert(followBtnAfterCancel && !followBtnAfterCancel.props.disabled && text(followBtnAfterCancel).trim() === '跟随最新正式计划', '取消后页头提供可点击的跟随最新正式计划按钮');

  // 3b) 点击“跟随最新正式计划”：先取消留在 v2（同样重读归档读票返 200 保草稿），再确认后原子清空草稿与脏守卫并切回跟随最新态读到 v3。
  nextPromptDecision = false;
  followBtnAfterCancel.props.onClick();
  await mounted.settle();
  assert.equal(prompts.length, 2, '显式切回当前正式计划前弹离开确认');
  assert.equal(detailCalls.at(-1).status, 200, '显式切版取消后真实 FieldDetail 仍返 200');
  assert.equal(WorkbenchGuards.hasDirty(), true, '显式切版取消后草稿完好');
  nextPromptDecision = true;
  mounted.nodes.find(n => n.props && n.props['data-field-action'] === 'follow-latest').props.onClick();
  await mounted.settle();
  assert.equal(prompts.length, 3);
  assert.equal(WorkbenchGuards.hasDirty(), false, '确认跟随最新正式计划后原子清空旧版 drafts.current 与脏守卫');
  assert.equal(lastTableProps.opened, null, '确认切版清空旧打开任务');
  assert.equal(viewCalls.at(-1).plan_ref, undefined, '跟随最新正式计划后恢复省略 plan_ref 的跟随态');
  assert.equal(viewCalls.at(-1).query, 'B2', '跟随最新正式计划后保留独立筛选');
  assert(!mounted.nodes.some(n => n.props && n.props['data-field-action'] === 'follow-latest'), '切回最新正式版后隐藏历史退出按钮');

  // 4. 在 v3 上留存另一任务的脏草稿（当前无打开编辑器），点“查看最后排程 v1”：取消保稿，确认原子清稿并切到历史 v1。
  await lastTableProps.onOpen(taskV3A);
  await mounted.settle();
  mounted.nodes.find(n => n.type === 'button' && text(n).trim() === '新增本次报工').props.onClick();
  await mounted.settle();
  lastEditorProps.onDraft({ dirty: true, draft: { completed_quantity: '2' } });
  await mounted.settle();
  await lastTableProps.onOpen(taskV3B);
  await mounted.settle();
  assert.equal(WorkbenchGuards.hasDirty(), true, '其他任务暂存脏草稿触发守卫');
  await submitFilter('B-CLOSED');
  const closedJumpBtn = mounted.nodes.find(n => n.type === 'button' && text(n).replace(/\s+/g, '') === '查看最后排程v1');
  assert(closedJumpBtn && !closedJumpBtn.props.disabled, '存在其他任务脏草稿时查看最后排程按钮可点击并走确认');
  nextPromptDecision = false;
  closedJumpBtn.props.onClick();
  await mounted.settle();
  assert.equal(prompts.length, 4);
  assert.equal(WorkbenchGuards.hasDirty(), true, '取消查看最后排程保留其他任务草稿');
  nextPromptDecision = true;
  mounted.nodes.find(n => n.type === 'button' && text(n).replace(/\s+/g, '') === '查看最后排程v1').props.onClick();
  await mounted.settle();
  assert.equal(prompts.length, 5);
  assert.equal(WorkbenchGuards.hasDirty(), false, '确认切入历史版本后原子清空其他任务旧版草稿，不再卡死 dirty=true');
  assert.equal(viewCalls.at(-1).plan_ref, planV1);
  assert(mounted.nodes.some(n => n.props && n.props['data-field-plan-status'] === 'historical' && text(n).includes('历史版本 v1')));
  assert(mounted.nodes.some(n => n.props && n.props['data-field-action'] === 'follow-latest' && !n.props.disabled));

  // 5. 切回跟随态 v3，留脏草稿后发 v4，点刷新并确认 -> 原子清稿直接进入 v4 跟随态。
  mounted.nodes.find(n => n.props && n.props['data-field-action'] === 'follow-latest').props.onClick();
  await mounted.settle();
  await lastTableProps.onOpen(taskV3A);
  await mounted.settle();
  mounted.nodes.find(n => n.type === 'button' && text(n).trim() === '新增本次报工').props.onClick();
  await mounted.settle();
  lastEditorProps.onDraft({ dirty: true, draft: { completed_quantity: '1' } });
  await mounted.settle();
  latestVersion = 4;
  nextPromptDecision = true;
  mounted.nodes.find(n => n.props && n.props['aria-label'] === '刷新现场记录').props.onClick();
  await mounted.settle();
  assert.equal(prompts.length, 6);
  assert.equal(WorkbenchGuards.hasDirty(), false, '跟随态升版确认后原子清空草稿');
  assert.equal(viewCalls.at(-1).plan_ref, undefined, '升版确认后仍保持跟随最新态');
  assert.equal(lastTableProps.tasks[0].task_ref, taskV4A);
  mounted.unmount();

  // 6. 固定在当前最新版 v4 时点击“跟随最新正式计划”：服务端仍为 v4，0 弹窗解除固定并完整保住打开任务、编辑器与脏草稿。
  const pinnedLatest = host.mount(FieldWorkspace, { initialContext: { plan_ref: planV4, plan_pinned: true, task_ref: taskV4A }, onNavigate() {} });
  await pinnedLatest.settle();
  assert(pinnedLatest.nodes.some(n => n.props && n.props['data-field-plan-status'] === 'pinned' && text(n).includes('固定版本 v4')));
  pinnedLatest.nodes.find(n => n.type === 'button' && text(n).trim() === '新增本次报工').props.onClick();
  await pinnedLatest.settle();
  lastEditorProps.onDraft({ dirty: true, draft: { completed_quantity: '3' } });
  await pinnedLatest.settle();
  assert.equal(WorkbenchGuards.hasDirty(), true);
  const promptsBeforeUnpin = prompts.length;
  pinnedLatest.nodes.find(n => n.props && n.props['data-field-action'] === 'follow-latest').props.onClick();
  await pinnedLatest.settle();
  assert.equal(prompts.length, promptsBeforeUnpin, '固定在当前最新版点跟随最新正式计划必须 0 次弹窗');
  assert.equal(viewCalls.at(-1).plan_ref, undefined, '解除固定后发送省略 plan_ref 的跟随读取');
  assert.equal(detailCalls.at(-1).status, 200, '同版解除固定后详情按新读票正常返回 200');
  assert.equal(WorkbenchGuards.hasDirty(), true, '同版解除固定完整保住未保存草稿与离开守卫');
  assert.equal(lastTableProps.opened, taskV4A, '同版解除固定保住当前打开任务');
  assert(pinnedLatest.nodes.some(n => n.props && n.props['data-field-editor'] === taskV4A), '同版解除固定保住编辑器');
  assert.equal(lastEditorProps.retained.draft.completed_quantity, '3', '同版解除固定保住草稿内容');
  assert(!pinnedLatest.nodes.some(n => n.props && n.props['data-field-plan-status']), '同版解除固定后移除固定版本徽章');
  assert(!pinnedLatest.nodes.some(n => n.props && n.props['data-field-action'] === 'follow-latest'), '同版解除固定后隐藏跟随最新正式计划按钮');
  pinnedLatest.unmount();

  // 7. 按 operation_ref 定位落到第 2 页 + 暂存草稿收起行 + 升版取消留在归档第 2 页，重开行恢复草稿。
  latestVersion = 3;
  const pagedFollow = host.mount(FieldWorkspace, { initialContext: { operation_ref: opB, table: { size: 1 } }, onNavigate() {} });
  await pagedFollow.settle();
  assert.equal(viewCalls.at(-1).operation_ref, opB, '按 operation_ref 定位首次读取携带 operation_ref');
  assert.equal(viewCalls.at(-1).page, undefined, '按 operation_ref 定位首次读取省略 page');
  assert.deepEqual(lastTableProps.tasks.map(t => t.task_ref), [taskV3B], '后端定位返回第 2 页任务');
  assert.equal(lastTableProps.opened, taskV3B, '按 operation_ref 定位后自动展开目标工序');
  pagedFollow.nodes.find(n => n.type === 'button' && text(n).trim() === '新增本次报工').props.onClick();
  await pagedFollow.settle();
  lastEditorProps.onDraft({ dirty: true, draft: { completed_quantity: '6' } });
  await pagedFollow.settle();
  await lastTableProps.onOpen(taskV3B);
  await pagedFollow.settle();
  assert.equal(lastTableProps.opened, null, '收起第 2 页工序行后 opened 为 null');
  assert.equal(WorkbenchGuards.hasDirty(), true, '收起行后暂存草稿仍触发离开守卫');
  latestVersion = 4;
  nextPromptDecision = false;
  const promptsBeforePagedCancel = prompts.length;
  pagedFollow.nodes.find(n => n.props && n.props['aria-label'] === '刷新现场记录').props.onClick();
  await pagedFollow.settle();
  assert.equal(prompts.length, promptsBeforePagedCancel + 1, '升版刷新有暂存草稿时弹一次离开确认');
  assert.equal(viewCalls.at(-1).plan_ref, planV3, '升版取消后归档重读携带原版 plan_ref');
  assert.equal(viewCalls.at(-1).page, 2, '升版取消后归档重读携带实际落定页码 2');
  assert.equal(viewCalls.at(-1).size, 1, '升版取消后归档重读保留每页条数 1');
  assert.deepEqual(lastTableProps.tasks.map(t => t.task_ref), [taskV3B], '归档重读仍停在第 2 页目标工序');
  assert.equal(lastTableProps.opened, null, '归档重读后保持行收起态');
  await lastTableProps.onOpen(taskV3B);
  await pagedFollow.settle();
  assert.equal(lastTableProps.opened, taskV3B, '归档第 2 页重新点开目标工序行');
  assert(pagedFollow.nodes.some(n => n.props && n.props['data-field-editor'] === taskV3B), '重新点开后恢复暂存编辑器');
  assert.equal(lastEditorProps.retained.draft.completed_quantity, '6', '重新点开后完整恢复原暂存草稿');
  pagedFollow.unmount();

  // 8. 历史版已结案工序维护保存后点“跟随最新正式计划”跨版清除旧保存横幅。
  const FieldContract = ctx.__wbRuntime.getModule('FieldContract.js').default;
  const histReportRef = ref(541), histRevisionRef = ref(542);
  const histReport = {
    report_ref: histReportRef, revision_ref: histRevisionRef, report_no: 'R-HIST-1',
    recorded_plan_relation: 'current',
    completed_quantity: 10, actual_start: '2026-12-05T08:00:00', actual_end: '2026-12-05T10:00:00',
    processing_hours_applicable: true, effective_processing_hours: 2,
    actual_machine_label: 'M1', actual_operator_label: '张三',
    actual_machine_ref: null, actual_operator_ref: null,
    temporary_cover: false, remark: '原备注', correction_history: [],
    write_context: { write_token: 'w'.repeat(32), capabilities: { supplement: false, correct: true, report_void: false }, blocked_reasons: [] },
  };
  planByVersion[2].tasks = [{
    ...makeTask(taskV2A, planV2, opA, 'B2'),
    execution: {
      execution_state: 'complete', data_quality: 'complete',
      known_completed_quantity: 10, remaining_quantity: 0, unknown_record_count: 0,
      data_gaps: [], reports: [histReport], voided_reports: [],
      open_pause: null, finish_estimate: null, closed_out_maintenance: true,
      write_context: { write_token: 'w'.repeat(32), capabilities: { create: false }, blocked_reasons: [{ action: 'create', message: '批次已结案，不可新增报工。' }] },
    },
  }];
  latestVersion = 3;
  const histMounted = host.mount(FieldWorkspace, { initialContext: { plan_ref: planV2, task_ref: taskV2A }, onNavigate() {} });
  await histMounted.settle();
  const histSaveStatus = () => {
    const node = histMounted.nodes.find(n => n.props && String(n.props.className || '').includes('field-save-status'));
    return node ? text(node).trim() : '';
  };
  histMounted.nodes.find(n => n.type === 'button' && n.props['aria-label'] === '更正 R-HIST-1').props.onClick();
  await histMounted.settle();
  assert.equal(lastEditorProps.action, 'correct');
  assert.equal(lastEditorProps.task.execution.closed_out_maintenance, true);
  assert.equal(FieldContract.fieldReadonly(lastEditorProps.task, lastEditorProps.record, 'correct', 'remark'), false);
  const correctInput = FieldContract.input(
    { ...FieldContract.draft(lastEditorProps.record), remark: '已结案维护备注', reason: '补充遗漏备注', declared_operator: '王班长' },
    { task: lastEditorProps.task, record: lastEditorProps.record, action: 'correct', choice: null }
  );
  await lastEditorProps.command.submit('execution', 'correct', lastEditorProps.record.report_ref, lastEditorProps.record.write_context, correctInput);
  await histMounted.settle();
  assert(!histMounted.nodes.some(n => n.props && n.props['data-field-editor']), '更正确收后由 FieldWorkspace 自动收起编辑器，不需要另点“刷新已确认结果”');
  assert.equal(correctCalls.length, 1, '已结案工序更正提交命中 reports/*/correct');
  assert.equal(correctCalls[0].body.input.remark, '已结案维护备注');
  assert.equal(correctCalls[0].body.input.reason, '补充遗漏备注');
  assert.equal(histSaveStatus(), '已保存并刷新最新报工。', '历史版已结案维护保存后展示保存成功横幅');
  histMounted.nodes.find(n => n.props && n.props['data-field-action'] === 'follow-latest').props.onClick();
  await histMounted.settle();
  assert.equal(viewCalls.at(-1).plan_ref, undefined, '点跟随最新正式计划后切回跟随最新态');
  assert.equal(histSaveStatus(), '', '跨版切回当前正式计划后旧版保存成功横幅原子清除');
  assert(!histMounted.nodes.some(n => n.props && String(n.props.className || '').includes('field-save-status')), '新版页面不残留旧版 field-save-status 节点');

  unsub();
  histMounted.unmount();
}

async function testActualGanttFollowLatestAndRunAdoption() {
  const files = [
    'shared/contract/kit.js',
    'shared/hours.js',
    'shared/session/query.js',
    'ActualGanttContract.js',
    'ActualGanttWorkspace.jsx',
    'RunAdoptionAPI.js',
    'RunAdoptionControls.jsx',
  ];
  const map = compileMap(files);
  const ctx = vm.createContext({
    console, Math, Number, String, Boolean, Array, Object, JSON, Set, Map, Date, RegExp, Promise, AbortController, DOMException,
    requestAnimationFrame: fn => { fn(); return 1; }, cancelAnimationFrame() {},
    ResizeObserver: class { observe() {} disconnect() {} },
    matchMedia: query => ({
      media: String(query), matches: false,
      addEventListener() {}, removeEventListener() {},
      addListener() {}, removeListener() {},
    }),
    innerWidth: 1280, innerHeight: 800,
  });
  ctx.window = ctx;
  const { React, host } = makeReact(ctx);
  const planV1 = ref(601), planV2 = ref(602), taskV1 = ref(611), taskV2 = ref(612), op1 = ref(621), reportV1 = ref(631);
  let latestPlanRef = planV1;
  let loadGate = null;
  let nextLoadError = null;
  const loadCalls = [], exportCalls = [], snapshots = [], navEvents = [];
  let lastRangeProps = null, lastToolbarProps = null;
  const runtimeStubs = {
    'ActualGanttModel.js': {
      default: {
        views: { machine: '设备', operator: '人员', batch: '批次' },
        lateLabels: { all: '全部', finishLate: '晚完工', unclosed: '未闭环' },
        feedbackLabels: { all: '全部工序', reported: '有报工', unreported: '待报工' },
        time: String, wire: String,
        prepare: data => ({ taskIndex: new Map(data.items.map(item => [item.task.task_ref, { item, search: item.task.batch_id.toLowerCase(), reportIndex: new Map(), gapReports: [] }])), labels: {} }),
        groupPrepared: prepared => ({ groups: [], taskIndex: prepared.taskIndex }),
        selectPrepared: grouped => ({ groups: grouped.groups, items: [], taskIndex: grouped.taskIndex }),
        layoutPrepared: visible => ({ groups: visible.groups, items: visible.items, counts: { all: 0, finishLate: 0, unclosed: 0 }, latestReport: null, height: 100, start: 0, end: 1000, asOf: 500, shownRefs: new Set(visible.taskIndex.keys()), taskIndex: visible.taskIndex, locations: new Map(), reportLocations: new Map(), laneLocations: new Map(), labels: {} }),
        metrics: () => ({ complete: 0, reported: 0, pending: 1, average: null }),
        describe: () => [],
        graphLocations: () => new Map(),
        isExternal: () => false,
        taskLaneId: () => 'm1',
        relaxFilters: () => ({}),
      },
    },
    'ActualGanttWindow.js': { default: { dimensions: () => ({ labelWidth: 120, viewport: 800 }), initial: () => ({ zoom: 1, centerTime: 500, taskRef: null, reportRef: null, groupId: null }), recentFocus: () => null, capture: () => ({ top: 0, windowSpan: 1000, centerAt: 500 }), restoreZoom: () => 1, restoreLeft: () => 0 } },
    'ResourceControls.jsx': {
      default: { timelineZoomKey: () => null, timelineZoomStep: z => z },
      Button: ({ children, ...props }) => React.createElement('button', { type: 'button', ...props }, children),
      ErrorBox: ({ error }) => error ? React.createElement('div', { role: 'alert' }, error.message) : null,
      Modal: ({ children, footer, title }) => React.createElement('div', { 'data-modal': title }, children, footer),
      Field: ({ children }) => React.createElement('div', null, children),
    },
    'ActualGanttControls.jsx': {
      Toolbar: props => { lastToolbarProps = props; return null; },
      Range: props => { lastRangeProps = props; return null; },
      Chain: () => null,
    },
    'PlanAPI.js': { default: { catalog: async () => ({ data: { plans: [{ plan_ref: latestPlanRef, is_current_official: true }] } }) } },
    'PlanSelectionModel.js': { default: { defaultPlan: plans => plans[0] || null } },
    'ActualGanttAPI.js': {
      default: {
        load: async input => {
          loadCalls.push(JSON.parse(JSON.stringify(input)));
          if (loadGate) {
            const gate = loadGate;
            loadGate = null;
            await gate.promise;
          }
          if (nextLoadError) {
            const err = nextLoadError;
            nextLoadError = null;
            throw err;
          }
          const isV1 = input.plan_ref === planV1;
          const isCurrent = input.plan_ref === latestPlanRef;
          return {
            meta: { as_of: '2026-10-12T12:00:00', snapshot_ref: ('a' + loadCalls.length).padEnd(32, '0') },
            data: {
              scope: input,
              plan: { plan_ref: input.plan_ref, display_name: isV1 ? '正式计划 v1' : '正式计划 v2', is_current_official: isCurrent, version: isV1 ? 1 : 2 },
              resources: [],
              items: [{ task: { task_ref: isV1 ? taskV1 : taskV2, operation_ref: op1, batch_id: 'B1', sequence: 10, process_label: '车削' }, execution: { reports: [] }, deviation: {} }],
              task_count: 1, axis_span: { start: '2026-10-12T08:00:00', end: '2026-10-12T16:00:00' },
              execution_summary: { complete: 0, reported: 0, pending: 1, average_finish_deviation_minutes: null },
              gantt_graph: { state: 'available', critical_task_refs: [], critical_edges: [] },
            },
          };
        },
        export: async (scope, options) => {
          exportCalls.push({ scope: JSON.parse(JSON.stringify(scope)), options: JSON.parse(JSON.stringify(options)) });
          return { filename: 'actual.csv', blob: {} };
        },
      },
    },
    'WorkbenchTerms.js': { default: { current_official: '当前正式', historical_official: '历史正式', data_as_of: String, plan_version: v => 'v' + v, overdue: '超期', download_started: String, handler: '经办人' } },
    'WorkbenchCaption.jsx': { default: { useCaption() {} } },
    'GanttGraph.js': { default: { create: () => ({ nodes: new Map() }), selection: () => null, locationIndex: () => null, paths: () => null } },
    'WorkbenchPageContext.jsx': { default: { useSnapshot(value, ready) { if (ready && value) snapshots.push(JSON.parse(JSON.stringify(value))); }, usePageLocate: () => ({ unlockSidebar() {}, scrollRestored: true, locateBoard: false, consumeLocateBoard() {} }) } },
    'GanttPresentation.js': { default: { axis: () => [] } },
    'shared/network/transport.js': { default: { saveBlob() {} } },
    'WorkbenchControls.jsx': { default: { EmptyState: () => null, usePrintLayout: () => false } },
    'WorkbenchFormat.js': { default: { number: String } },
    'GanttGraphLayer.jsx': { default: { Controls: () => null, Lines: () => null } },
    'GanttPresentationUI.jsx': { default: { Axis: () => null } },
    'ActualGanttRows.jsx': { default: () => null },
    'GanttRouteList.jsx': { default: () => null },
    'WorkbenchHandlerMemory.js': { default: { useHint: () => null } },
  };
  for (const name of files) {
    if (ctx.__wbRuntime) { for (const [k, v] of Object.entries(runtimeStubs)) ctx.__wbRuntime.setStub(k, v); }
    vm.runInContext(map.get(name), ctx, { filename: name });
    for (const [k, v] of Object.entries(runtimeStubs)) ctx.__wbRuntime.setStub(k, v);
  }
  const { ActualGanttSession } = ctx.__wbRuntime.getModule('ActualGanttWorkspace.jsx');
  const { Dialog: RunAdoptDialog } = ctx.__wbRuntime.getModule('RunAdoptionControls.jsx');

  // 1. 跟随最新态带独立筛选恢复：解析最新 v1 并透传筛选，但绝不把 plan_ref 写入 scope 或 pageContext；导出仍带当次会话 plan_ref。
  const follow = host.mount(ActualGanttSession, {
    initialContext: { scope: { plan_finish_date_from: '2026-10-12', plan_finish_date_to: '2026-10-13', batch_ids: ['B1'] } },
    onNavigate: (target, context) => navEvents.push({ target, context }),
  });
  await follow.settle();
  assert.deepEqual(loadCalls.at(-1), { plan_ref: planV1, plan_finish_date_from: '2026-10-12', plan_finish_date_to: '2026-10-13', batch_ids: ['B1'] });
  assert.equal(lastRangeProps.scope.plan_ref, undefined, '跟随态 Range 不被反写 plan_ref');
  assert.equal(snapshots.at(-1).plan_ref, undefined, '跟随态页面记忆不写入顶层 plan_ref');
  assert.equal(snapshots.at(-1).scope.plan_ref, undefined, '跟随态页面记忆不写入 scope.plan_ref');
  assert.equal(snapshots.at(-1).scope.plan_finish_date_from, '2026-10-12', '跟随态页面记忆保留独立筛选');
  assert(!follow.nodes.some(n => n.props && n.props['data-actual-action'] === 'follow-latest'), '跟随态不显示跟随最新正式计划');

  // 导出仍使用当次读快照的 plan_ref。
  lastToolbarProps.onExport();
  follow.update();
  await follow.nodes.find(n => n.type === 'button' && text(n).trim() === '下载 CSV').props.onClick();
  await follow.settle();
  assert.equal(exportCalls.at(-1).scope.plan_ref, planV1, '跟随态导出携带当次读快照的 plan_ref');

  // 跟随态落定在 v1 后选中工序、报工与只看选中：通用 useSnapshot 记忆仍省略 plan_ref 且清空版本专属状态，
  // 但下钻现场记录的 return_to.context 显式成对携带当前版本 plan_ref、task_ref 与完整 actual_view。
  lastToolbarProps.patch({ selected: taskV1, report: reportV1, onlySelected: true });
  await follow.settle();
  assert.equal(snapshots.at(-1).plan_ref, undefined, '跟随态选中工序后页面记忆仍省略 plan_ref');
  assert.equal(snapshots.at(-1).task_ref, undefined, '跟随态选中工序后页面记忆仍省略 task_ref');
  assert.equal(snapshots.at(-1).scope.plan_ref, undefined, '跟随态选中工序后页面记忆仍省略 scope.plan_ref');
  // 查看状态 actual_view.view 只存查看偏好：所选工序与报工整键不写（不是写成空值），版本专属的选择只在顶层 task_ref / report_ref。
  assert(!('selected' in snapshots.at(-1).actual_view.view), '跟随态页面记忆的查看状态不带 selected 键');
  assert(!('report' in snapshots.at(-1).actual_view.view), '跟随态页面记忆的查看状态不带 report 键');
  assert.equal(snapshots.at(-1).actual_view.view.onlySelected, false, '跟随态页面记忆不带版本专属 onlySelected');
  follow.nodes.find(n => n.type === 'button' && text(n).trim() === '现场记录').props.onClick();
  const fieldDrillNav = navEvents.at(-1);
  assert.equal(fieldDrillNav.target, 'field');
  assert.equal(fieldDrillNav.context.plan_ref, planV1);
  assert.equal(fieldDrillNav.context.task_ref, taskV1);
  const drillReturnCtx = fieldDrillNav.context.return_to.context;
  assert.equal(fieldDrillNav.context.return_to.view, 'fieldgantt');
  assert.equal(drillReturnCtx.plan_ref, planV1, '跟随态下钻现场记录的 return_to.context 显式携带当前版本 plan_ref');
  assert.equal(drillReturnCtx.task_ref, taskV1, '跟随态下钻现场记录的 return_to.context 成对携带当前选中 task_ref');
  assert.equal(drillReturnCtx.scope.plan_ref, undefined, '跟随态下钻现场记录的 return_to.context.scope 不嵌所看版本（plan_ref 只放顶层 entry）');
  assert.equal(drillReturnCtx.report_ref, reportV1, '跟随态下钻 return_to.context 顶层成对携带当前选中报工 report_ref');
  assert(!('selected' in drillReturnCtx.actual_view.view), '跟随态下钻 return_to.context 的查看状态不带 selected 键（顶层 task_ref 承载）');
  assert(!('report' in drillReturnCtx.actual_view.view), '跟随态下钻 return_to.context 的查看状态不带 report 键（顶层 report_ref 承载）');
  assert.equal(drillReturnCtx.actual_view.view.onlySelected, true, '跟随态下钻 return_to.context 保留 onlySelected');

  // 发布 v2 后点击刷新：刷新在途（result=null、屏上为 v1 过渡图）点“计划甘特”不漏传过渡旧版 planV1，改传 follow_latest: true；
  // 刷新落地后自动读到 v2 并保留独立筛选，清空旧版选中任务。
  latestPlanRef = planV2;
  const refreshGate = deferred();
  loadGate = refreshGate;
  follow.nodes.find(n => n.props && n.props['aria-label'] === '刷新实际甘特').props.onClick();
  await follow.settle();
  follow.nodes.find(n => n.type === 'button' && text(n).trim() === '计划甘特').props.onClick();
  follow.update();
  follow.nodes.find(n => n.type === 'button' && text(n).trim() === '确认打开计划甘特').props.onClick();
  const inFlightNav = navEvents.at(-1);
  assert.equal(inFlightNav.target, 'gantt');
  assert.equal(inFlightNav.context.plan_ref, undefined, '跟随态刷新在途点计划甘特禁止读取过渡旧版 plan_ref');
  assert.equal(inFlightNav.context.follow_latest, true, '跟随态刷新在途点计划甘特传 follow_latest: true');
  assert.equal(inFlightNav.context.return_to.context.plan_ref, undefined, '跟随态刷新在途 return_to.context 不泄露过渡旧版 plan_ref');
  refreshGate.resolve();
  await follow.settle();
  assert.deepEqual(loadCalls.at(-1), { plan_ref: planV2, plan_finish_date_from: '2026-10-12', plan_finish_date_to: '2026-10-13', batch_ids: ['B1'] });
  assert.equal(lastToolbarProps.view.selected, null, '跟随态跨版升级清空旧版选中任务');
  assert.equal(lastToolbarProps.view.onlySelected, false, '跟随态跨版升级关闭只看选中');
  follow.unmount();

  // 将下钻时保存的 return_to.context 喂回 ActualGanttSession（此时最新正式计划已是 v2）：完整恢复 v1、选中工序、报工与只看选中。
  const returned = host.mount(ActualGanttSession, {
    initialContext: JSON.parse(JSON.stringify(drillReturnCtx)),
    onNavigate() {},
  });
  await returned.settle();
  assert.deepEqual(loadCalls.at(-1), { plan_ref: planV1, plan_finish_date_from: '2026-10-12', plan_finish_date_to: '2026-10-13', batch_ids: ['B1'] });
  assert.equal(lastToolbarProps.view.selected, taskV1, 'return_to.context 回流挂载后恢复选中工序');
  assert.equal(lastToolbarProps.view.report, reportV1, 'return_to.context 回流挂载后恢复报工选择');
  assert.equal(lastToolbarProps.view.onlySelected, true, 'return_to.context 回流挂载后恢复 onlySelected');
  returned.unmount();

  // 1b. 跟随最新态首次整版读取返回 413 query_too_large：保留 <Range> 表单可直接缩小日期或批次范围重读成功。
  lastRangeProps = null;
  nextLoadError = Object.assign(new Error('现场甘特数据太多，请缩小范围。'), { code: 'query_too_large', status: 413 });
  const oversized = host.mount(ActualGanttSession, { initialContext: {}, onNavigate() {} });
  await oversized.settle();
  assert(lastRangeProps !== null, '跟随态首读 413 必须保留 <Range> 缩小范围表单');
  lastRangeProps.onApply({ plan_finish_date_from: '2026-10-12', plan_finish_date_to: '2026-10-13' });
  await oversized.settle();
  assert.deepEqual(loadCalls.at(-1), { plan_ref: planV2, plan_finish_date_from: '2026-10-12', plan_finish_date_to: '2026-10-13' });
  oversized.unmount();

  // 2. 固定查看历史版 v1：页头显示“历史版本 v1”与“跟随最新正式计划”，点击后清 plan_ref/task_ref 切回跟随最新读到 v2。
  const pinned = host.mount(ActualGanttSession, {
    initialContext: { plan_ref: planV1, task_ref: taskV1, scope: { plan_finish_date_from: '2026-10-12', plan_finish_date_to: '2026-10-13' } },
    onNavigate() {},
  });
  await pinned.settle();
  assert(pinned.nodes.some(n => n.props && n.props['data-actual-plan-status'] === 'historical' && text(n).includes('历史版本 v1')));
  const metaNode = pinned.nodes.find(n => n.props && n.props.className === 'fg-heading-meta');
  assert(metaNode && text(metaNode).includes(' 历史版本 v1') && !text(metaNode).includes('00历史版本'), 'ActualGanttWorkspace 顶栏刷新时间与状态间保留显式空格分隔');
  const returnCurrentBtn = pinned.nodes.find(n => n.props && n.props['data-actual-action'] === 'follow-latest');
  assert(returnCurrentBtn && !returnCurrentBtn.props.disabled && text(returnCurrentBtn).trim() === '跟随最新正式计划', '历史版实际甘特展示跟随最新正式计划按钮');
  returnCurrentBtn.props.onClick();
  await pinned.settle();
  assert.deepEqual(loadCalls.at(-1), { plan_ref: planV2, plan_finish_date_from: '2026-10-12', plan_finish_date_to: '2026-10-13' });
  assert.equal(snapshots.at(-1).plan_ref, undefined, '跟随最新正式计划后不再把 plan_ref 写入记忆');
  assert(!pinned.nodes.some(n => n.props && n.props['data-actual-action'] === 'follow-latest'));
  pinned.unmount();

  // 3. 候选正式采用成功后点击“进入正式计划”：走跟随最新态 onNavigate('analysis', {})，不再钉死新发 plan_ref。
  const adoptNav = [];
  const adopt = host.mount(RunAdoptDialog, {
    value: { candidate_ref: ref(701), run_ref: ref(702), baseline: { plan_ref: planV1, version: 1 }, task_count: 3 },
    result: { receipt_ref: 'c'.repeat(32), data: { official_plan: { plan_ref: planV2, version: 2 }, row_count: 3 } },
    committedInput: { reason: '', declared_operator: '王班长' },
    memoryNotice: '', preview: null, candidateDisplay: null,
    draft: { reason: '', declared_operator: '王班长' }, busy: false, unconfirmed: false, error: null, canStart: true,
    guardOwner: 'g', onChange() {}, onClose() {}, onPreview() {}, onConfirm() {}, onReplay() {},
    onNavigate: (view, context) => adoptNav.push({ view, context }),
  });
  adopt.nodes.find(n => n.type === 'button' && text(n).trim() === '进入正式计划').props.onClick();
  assert.deepEqual(JSON.parse(JSON.stringify(adoptNav)), [{ view: 'analysis', context: {} }], '候选采用“进入正式计划”保持 analysis 视图且省略 plan_ref 跟随最新');
  adopt.unmount();
}

(async () => {
  await testFieldDetailProgressAndPinGuard();
  await testFieldA11AbandonReloadMatrix();
  testBatchPinUI();
  testPlanDetailsUIPausedAndContinuation();
  await testBatchWorkspacePinReplayAndBulkPinRemoved();
  testSegmentRolePresentationAndEffort();
  testActualGanttModelFrozenSegmentAndDiamonds();
  testFourColorTierBadgeCss();
  await testFieldWorkspaceVersionLifecycleAndDraftReset();
  await testActualGanttFollowLatestAndRunAdoption();
  console.log('Batch 5 UI contracts passed: field progress/replay/A11 abandon matrix, batch pin replay, segment roles, ActualGanttModel diamonds, 5-tier CSS, B3 follow-latest/draft-reset/adoption');
})().catch(err => { console.error(err.stack); process.exitCode = 1; });
