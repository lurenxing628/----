'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { compile } = require('../../scripts/workbench/compile.cjs');

const root = path.resolve(__dirname, '../..');
const appDir = path.join(root, 'frontend/workbench/app');
const ref = n => n.toString(16).padStart(48, '0');
const readSrc = name => ({ path: name, code: fs.readFileSync(path.join(appDir, name), 'utf8') });

function createReact() {
  let idSeq = 0;
  const h = (type, props, ...children) => {
    const flat = children.flat(Infinity).filter(v => v !== null && v !== undefined && v !== false);
    const nextProps = { ...(props || {}), children: flat };
    return typeof type === 'function' ? type(nextProps) : { type, props: nextProps };
  };
  return {
    Fragment: 'fragment',
    createElement: h,
    cloneElement: (el, extra) => ({ ...el, props: { ...el.props, ...extra } }),
    Children: { map: (c, fn) => (c == null ? [] : (Array.isArray(c) ? c : [c]).map(fn)) },
    useId: () => ':diag-' + (++idSeq) + ':',
    useState: init => [typeof init === 'function' ? init() : init, () => {}],
    useReducer: (_r, init) => [init, () => {}],
    useRef: v => ({ current: v }),
    useMemo: fn => fn(),
    useCallback: fn => fn,
    useEffect: () => {},
    useLayoutEffect: () => {},
    useContext: ctx => ctx && ctx._currentValue,
  };
}

function text(tree, omitReferences = false) {
  if (tree === null || tree === undefined || tree === false) return '';
  if (typeof tree !== 'object') return String(tree);
  if (Array.isArray(tree)) return tree.map(child => text(child, omitReferences)).join('\n');
  if (omitReferences && tree.type === 'details' && tree.props && tree.props.className === 'wb-ref') return '';
  const children = tree.props && tree.props.children;
  if (children === undefined) return '';
  return (Array.isArray(children) ? children : [children]).map(child => text(child, omitReferences)).join('\n');
}

function walk(node, out = []) {
  if (!node || typeof node !== 'object') return out;
  if (Array.isArray(node)) { node.forEach(item => walk(item, out)); return out; }
  out.push(node);
  const children = node.props && node.props.children;
  if (children !== undefined) walk(children, out);
  return out;
}

function parseCsvLine(line) {
  const cells = [];
  let current = '', inQuotes = false;
  for (let i = 0; i < line.length; i++) {
    const ch = line[i];
    if (inQuotes) {
      if (ch === '"' && line[i + 1] === '"') { current += '"'; i++; }
      else if (ch === '"') inQuotes = false;
      else current += ch;
    } else if (ch === '"') {
      inQuotes = true;
    } else if (ch === ',') {
      cells.push(current);
      current = '';
    } else {
      current += ch;
    }
  }
  cells.push(current);
  return cells;
}

function makeDiagnosis(overrides = {}) {
  return {
    kind: 'planned_overdue',
    basis: 'run_admission',
    summary: '预计超期 6.5 小时，主要卡在车削前设备有其他安排。',
    explanation: '已确认：车床 M1 在开工前被 B2 车削与 B3 粗车占用；设备停机前，可用工时不够做完这道工序。可能线索：部分时段班次资料不足。',
    gap_text: '部分日期班次资料不足',
    suggestion: '建议先核对车床 M1 的占用与停机安排。',
    confirmed_items: [
      {
        code: 'machine_busy',
        label: '设备有其他安排',
        detail: '车床 M1 在开工前被 B2 车削与 B3 粗车占用。',
        duration_hours: 4.0,
        duration_text: '4.0 小时',
        references: [
          { label: '占用工序编号', value: ref(0x101) },
          { label: '占用工序编号', value: ref(0x102) },
          { label: '设备编号', value: ref(0x103) },
        ],
      },
      {
        code: 'insufficient_before_barrier',
        label: '设备停机前，可用工时不够做完这道工序。',
        detail: '连续可用工时少于所需标准工时 3.5 小时。',
        duration_hours: null,
        duration_text: null,
        references: [{ label: '受影响工序编号', value: ref(0x104) }],
      },
    ],
    possible_clues: [
      {
        code: 'calendar_unknown',
        label: '班次资料不足',
        detail: '2026-10-25 之后班次资料不足，相关等待时段暂按班次不明单列。',
        duration_hours: 2.5,
        duration_text: '2.5 小时',
        references: [],
      },
    ],
    ledger_items: [
      { phase: 'gap', label: '工序前后或工序内间隔', duration_hours: 4.0, duration_text: '4.0 小时' },
      { phase: 'planned_working', label: '计划加工时段', duration_hours: 3.5, duration_text: '3.5 小时' },
      { phase: 'planned_non_working', label: '计划跨休息时段', duration_hours: 12 / 3600, duration_text: '不到一分钟' },
    ],
    data_gaps: [
      { code: 'missing_calendar', message: '2026-10-25 之后班次资料不足，按班次不明处理。' },
    ],
    check_targets: [
      {
        label: '定位工序甘特',
        view: 'gantt',
        context: { plan_ref: ref(1), selected_task_ref: ref(2) },
        locate_board: true,
        enabled: true,
        reason: null,
      },
      {
        label: '查看设备资料',
        view: 'process',
        context: { source: 'production', kind: 'machine', entity_ref: ref(3) },
        locate_board: false,
        enabled: true,
        reason: null,
      },
      {
        label: '查看外协收发',
        view: 'outsourcing',
        context: {},
        locate_board: false,
        enabled: true,
        reason: null,
      },
    ],
    ...overrides,
  };
}

function loadContext(files, stubs = {}) {
  const React = createReact();
  const ctx = vm.createContext({
    React,
    window: {},
    console,
    Math, Number, String, Boolean, Array, Object, JSON, Set, Map, Date, RegExp, Error, TypeError, RangeError,
    __wbStubs: {
      'shared/ui/icons.jsx': { WorkbenchIcon: () => null, TransferIcon: () => null },
      'WorkbenchGuards.js': { subscribe: () => () => {}, useDirtyGuard: () => {} },
      'WorkbenchPageContext.jsx': { usePageLocate: () => ({ unlockSidebar: () => {}, locateBoard: false }), useSnapshot: () => {} },
      'shared/session/query.js': { useQuery: () => ({ result: null, shown: null, loading: false, error: null, reload: () => {} }) },
      'shared/session/async-action.js': { useAsyncAction: () => ({ busy: false, error: null, notice: '', run: () => {}, cancel: () => {}, clear: () => {} }) },
      'WorkbenchControls.jsx': { Pager: () => null, EmptyState: ({ title }) => React.createElement('div', {}, title) },
      'WorkbenchDetailPanel.jsx': ({ children }) => React.createElement('div', { className: 'wb-detail' }, children),
      ...stubs,
    },
  });
  ctx.window = ctx;
  const built = compile({ sources: files.map(readSrc), check_combined: false });
  for (const out of built.outputs) vm.runInContext(out.code, ctx, { filename: out.path });
  return { ctx, React, mod: name => ctx.__wbRuntime.getModule(name) };
}

// 1. WorkbenchDelayDiagnosis 共享组件：导出、摘要、面板分区、零 48-hex 泄露、按钮交互与禁用拦截
{
  const { React, mod } = loadContext(['WorkbenchDelayDiagnosis.jsx']);
  const Diag = mod('WorkbenchDelayDiagnosis.jsx');
  assert.equal(Diag.default, undefined, 'WorkbenchDelayDiagnosis 不导出冗余 default');
  assert.deepEqual(Array.from(Diag.DELAY_DIAGNOSIS_EXPORT_HEADERS), ['超期概况', '已确认情况与可能线索', '资料缺项', '建议先核对']);
  assert.deepEqual({ ...Diag.DELAY_DIAGNOSIS_SECTION_LABELS }, {
    title: '超期核对', summary: '超期概况', confirmed: '已确认情况', clues: '可能线索',
    ledger: '时间明细', gaps: '资料缺项', suggestion: '建议先核对',
    overlap_note: '同一时段可能有多种情况，各项时长不能相加。',
  });

  assert.equal(React.createElement(Diag.DelayDiagnosisSummary, { diagnosis: null }), null);
  assert.equal(React.createElement(Diag.DelayDiagnosisSummary, { diagnosis: undefined, empty: '—' }), '—');

  const sample = makeDiagnosis();
  const sumTree = React.createElement(Diag.DelayDiagnosisSummary, { diagnosis: sample });
  const sumText = text(sumTree, true);
  assert.ok(sumText.includes(sample.summary), '摘要展示 summary');
  assert.ok(sumText.includes('资料缺项 1 项'), '有缺项时展示缺项数量徽章');

  const noGapTree = React.createElement(Diag.DelayDiagnosisSummary, { diagnosis: makeDiagnosis({ data_gaps: [] }) });
  assert.ok(!text(noGapTree, true).includes('资料缺项'), '无缺项时不渲染缺项徽章');

  const clicked = [];
  const panelTree = React.createElement(Diag.DelayDiagnosisPanel, {
    diagnosis: sample,
    onNavigateTarget: target => clicked.push(target),
  });
  const visible = text(panelTree, true);
  const full = text(panelTree, false);

  for (const heading of ['超期核对', '超期概况', '已确认情况', '可能线索', '时间明细', '资料缺项', '建议先核对', '同一时段可能有多种情况，各项时长不能相加。']) {
    assert.ok(visible.includes(heading), '面板正文应包含：' + heading);
  }
  // 精确断言 .wb-delay-diag-duration 与 [data-ledger-phase] dd 节点自身文本（防单点变异删掉 item.duration_text 假绿）
  const durationNodes = walk(panelTree).filter(n => n.props && n.props.className === 'wb-delay-diag-duration');
  assert.deepEqual(durationNodes.map(n => text(n).trim()), ['4.0 小时', '2.5 小时'], '明细条目时长节点必须直出后端 duration_text');
  const confirmedSection = walk(panelTree).find(n => n.props && n.props['data-diagnosis-items'] === 'confirmed');
  const proofItem = walk(confirmedSection).find(n => n.props && n.props['data-item-code'] === 'insufficient_before_barrier');
  assert.ok(proofItem, '已确认区应渲染 insufficient_before_barrier 条目');
  assert.equal(walk(proofItem).filter(n => n.props && n.props.className === 'wb-delay-diag-duration').length, 0, '无时长确认条目（insufficient_before_barrier）不渲染 .wb-delay-diag-duration');
  const ledgerRows = walk(panelTree).filter(n => n.props && n.props['data-ledger-phase']);
  assert.equal(ledgerRows.length, 3, '时间明细必须渲染全部 3 条阶段行');
  const ledgerDurations = ledgerRows.map(row => {
    const dd = walk(row).find(n => n.type === 'dd');
    assert.ok(dd, '每个 [data-ledger-phase] 行必须包含 <dd>');
    return [row.props['data-ledger-phase'], text(dd).trim()];
  });
  assert.deepEqual(ledgerDurations, [
    ['gap', '4.0 小时'],
    ['planned_working', '3.5 小时'],
    ['planned_non_working', '不到一分钟'],
  ], '时间明细 [data-ledger-phase] dd 必须精确直出后端 duration_text');
  assert.ok(!/(?:^|[^\d.])0(?:\.0+)? 小时/.test(visible), '12 秒正时长绝不渲染成 0 小时或 0.0 小时');
  assert.ok(!/[0-9a-f]{48}/i.test(visible), '可见正文绝不泄露 48 位编号：' + visible);
  for (const leakedCode of ['planned_overdue', 'run_admission', 'machine_busy', 'insufficient_before_barrier', 'calendar_unknown', 'missing_calendar']) {
    assert.ok(!visible.includes(leakedCode), '可见正文绝不泄露内部英文码：' + leakedCode);
  }
  for (const expectedRef of [ref(0x101), ref(0x102), ref(0x103), ref(0x104)]) {
    assert.ok(full.includes(expectedRef), '编号应完整保留在折叠 wb-ref 中：' + expectedRef);
  }

  const buttons = walk(panelTree).filter(n => n.type === 'button');
  assert.equal(buttons.length, 3);
  buttons[0].props.onClick({ currentTarget: {} });
  buttons[1].props.onClick({ currentTarget: {} });
  buttons[2].props.onClick({ currentTarget: {} });
  assert.deepEqual(clicked.map(t => t.view), ['gantt', 'process', 'outsourcing'], '3 个受控 check_targets 按钮均正常触发跳转回调');
  assert.deepEqual(clicked[2].context, {}, '外协按钮受控上下文为空对象');
}

// 2. 正式计划（PlanDetailsUI.ProjectionTables + TaskDetail）挂载与跳转回调
{
  const { React, mod } = loadContext(['PlanDetailsUI.jsx'], {
    'PlanGantt.jsx': { PlanSegmentUI: () => null },
    'GanttRouteList.jsx': () => null,
  });
  const PlanDetailsUI = mod('PlanDetailsUI.jsx');
  const diag = makeDiagnosis();
  const clicked = [];
  const riskRow = {
    batch_ref: ref(10), batch_id: 'B1', part_no: 'P1', part_label: '阀体',
    due_date: '2026-10-20', due_state: 'specified', due_issue: null,
    completion_state: 'complete', delivery_source: 'planned', planned_finish: '2026-10-21T06:30:00',
    partial_planned_finish: null, risk: 'overdue', delay_hours: 6.5,
    unscheduled_operation_count: 0, ordinary_unscheduled_operation_count: 0, deferred_operation_count: 0,
    issues: [], delay_diagnosis: diag,
  };
  const onTimeRow = {
    ...riskRow, batch_ref: ref(11), batch_id: 'B2', risk: 'on_time', delay_hours: 0, delay_diagnosis: null,
  };
  const data = {
    plan: { plan_ref: ref(1), is_current_official: true },
    projections: {
      baseline: { state: 'unavailable', items: [] },
      delivery_risks: { state: 'available', summary: { closed_out_batch_count: 0, completed_actual_batch_count: 0 }, items: [riskRow, onTimeRow], issues: [] },
      occupancy: { state: 'available', resources: [], issues: [] },
      calendar: { state: 'available', resources: [], windows_complete: true, issues: [] },
    },
  };
  const prepared = {
    labels: new Map(),
    comparisons: new Map(),
    deliveryRisks: new Map([['B1', riskRow], ['B2', onTimeRow]]),
    taskIndex: new Map([[ref(20), { start: 0, end: 3600000 }]]),
    taskResources: new Map(),
  };
  const projTree = React.createElement(PlanDetailsUI.ProjectionTables, {
    data, prepared, tab: 'risk', onTab: () => {}, page: 0, onPage: () => {},
    onBatch: () => {}, onResource: () => {}, onDiagnosisTarget: t => clicked.push(t),
    capacitySlice: { loading: false, error: null, request: () => {} },
  });
  const projText = text(projTree, true);
  assert.ok(projText.includes('超期核对') && projText.includes(diag.summary), '正式计划交付风险表展示超期核对与摘要');
  assert.ok(!/[0-9a-f]{48}/i.test(projText), '正式计划交付风险表可见正文零 48-hex 泄露');

  const detailTree = React.createElement(PlanDetailsUI.TaskDetail, {
    data, prepared, graph: { graph: { state: 'available', nodes_complete: true } },
    selected: {
      task: {
        task_ref: ref(20), plan_ref: ref(1), operation_ref: ref(21), batch_id: 'B1', sequence: 10,
        process_label: '车削', quantity: 10, batch_quantity: 10, quantity_basis: 'run_admission',
        start: '2026-10-20T08:00:00', end: '2026-10-20T12:00:00', source: 'internal',
        machine_label: 'M1', operator_label: 'O1', retention_reason: 'none', occupied_segments: [],
      },
      before: false,
    },
    onSelect: () => {}, onRelated: () => {}, isStacked: () => false, renderTrial: () => null,
    onField: () => {}, onDiagnosisTarget: t => clicked.push(t), scope: {}, query: '', disabled: false,
    baselineSlice: { loading: false, error: null, request: () => {} },
    graphSlice: { loading: false, error: null, request: () => {} },
  });
  const detailText = text(detailTree, true);
  assert.ok(detailText.includes(diag.suggestion), '正式计划 TaskDetail 交付风险区挂载 DelayDiagnosisPanel');
  assert.ok(!/[0-9a-f]{48}/i.test(detailText), '正式计划 TaskDetail 可见正文零 48-hex 泄露');
  const targetBtn = walk(detailTree).find(n => n.type === 'button' && text(n) === '定位工序甘特');
  assert.ok(targetBtn);
  targetBtn.props.onClick({ currentTarget: {} });
  assert.equal(clicked.length, 1);

  // 2b. 1 秒正超期（1/3600 小时）在正式计划交付风险表与 TaskDetail 中展示“不到 0.001 小时”且保留精确 title
  const oneSec = 1 / 3600;
  const tinyRiskRow = { ...riskRow, batch_ref: ref(12), batch_id: 'B-TINY', delay_hours: oneSec };
  const tinyData = { ...data, projections: { ...data.projections, delivery_risks: { ...data.projections.delivery_risks, items: [tinyRiskRow] } } };
  const tinyPrepared = { ...prepared, deliveryRisks: new Map([['B-TINY', tinyRiskRow]]) };
  const tinyProjTree = React.createElement(PlanDetailsUI.ProjectionTables, {
    data: tinyData, prepared: tinyPrepared, tab: 'risk', onTab: () => {}, page: 0, onPage: () => {},
    onBatch: () => {}, onResource: () => {}, onDiagnosisTarget: () => {},
    capacitySlice: { loading: false, error: null, request: () => {} },
  });
  const tinyProjEl = walk(tinyProjTree).find(n => n.type === 'div' && text(n).trim() === '不到 0.001 小时');
  assert.ok(tinyProjEl, '正式计划交付风险表 1 秒正超期应展示“不到 0.001 小时”');
  assert.equal(tinyProjEl.props.title, String(oneSec) + ' 小时', '正式计划交付风险表保留完整精确 title');

  const tinyDetailTree = React.createElement(PlanDetailsUI.TaskDetail, {
    data: tinyData, prepared: tinyPrepared, graph: { graph: { state: 'available', nodes_complete: true } },
    selected: {
      task: {
        task_ref: ref(20), plan_ref: ref(1), operation_ref: ref(21), batch_id: 'B-TINY', sequence: 10,
        process_label: '车削', quantity: 10, batch_quantity: 10, quantity_basis: 'run_admission',
        start: '2026-10-20T08:00:00', end: '2026-10-20T12:00:00', source: 'internal',
        machine_label: 'M1', operator_label: 'O1', retention_reason: 'none', occupied_segments: [],
      },
      before: false,
    },
    onSelect: () => {}, onRelated: () => {}, isStacked: () => false, renderTrial: () => null,
    onField: () => {}, onDiagnosisTarget: () => {}, scope: {}, query: '', disabled: false,
    baselineSlice: { loading: false, error: null, request: () => {} },
    graphSlice: { loading: false, error: null, request: () => {} },
  });
  const tinyDetailEl = walk(tinyDetailTree).find(n => n.type === 'span' && text(n).trim() === '不到 0.001 小时');
  assert.ok(tinyDetailEl, '正式计划 TaskDetail 1 秒正超期应展示“不到 0.001 小时”');
  assert.equal(tinyDetailEl.props.title, String(oneSec) + ' 小时', '正式计划 TaskDetail 保留完整精确 title');
}

// 3. 候选方案（RunCandidateControls.Delivery + RunCandidateAnalysis.Batches）挂载
{
  const { React, mod } = loadContext(['RunCandidateControls.jsx', 'RunCandidateAnalysis.jsx'], {
    'RunOperationEffort.jsx': { Detail: () => null },
    'GanttRouteList.jsx': () => null,
  });
  const RCC = mod('RunCandidateControls.jsx');
  const RCA = mod('RunCandidateAnalysis.jsx');
  const diag = makeDiagnosis({
    check_targets: [{ label: '查看未排工序', view: 'gantt', context: { run_ref: ref(1), candidate_ref: ref(2), operation_ref: ref(3), candidate_tab: 'unplanned' }, locate_board: true, enabled: true, reason: null }],
  });
  const clicked = [];
  const delTree = React.createElement(RCC.Delivery, {
    data: {
      summary: { state: 'available', overdue_count: 1, known_overdue_count: 1, total_tardiness_hours: 6.5, known_tardiness_hours: 6.5, known_due_count: 1, batch_count: 1, due_eligible_count: 1, unknown_due_count: 0, excluded_due_count: 0, invalid_due_count: 0, closed_out_batch_count: 0, completed_actual_batch_count: 0 },
      issues: [], items_complete: true,
      items: [{
        batch_ref: ref(30), batch_id: 'B1', part_no: 'P1', part_label: '阀体', quantity: 10,
        operation_count: 2, scheduled_operation_count: 2, ordinary_unscheduled_operation_count: 0, deferred_operation_count: 0,
        due_date: '2026-10-20', due_state: 'specified', due_issue: null,
        planned_finish: '2026-10-21T06:30:00', partial_planned_finish: null,
        completion_state: 'complete', delivery_source: 'planned', risk: 'overdue', delay_hours: 6.5,
        last_operations: [], issues: [], delay_diagnosis: diag,
      }],
    },
    onLast: () => {}, busy: false, onDiagnosisTarget: t => clicked.push(t),
  });
  const delText = text(delTree, true);
  assert.ok(delText.includes('超期核对') && delText.includes(diag.summary), '候选 Delivery 表展示超期核对');
  assert.ok(!/[0-9a-f]{48}/i.test(delText), '候选 Delivery 表可见正文零 48-hex 泄露');
  walk(delTree).find(n => n.type === 'button' && text(n) === '查看未排工序').props.onClick({ currentTarget: {} });
  assert.equal(clicked[0].context.candidate_tab, 'unplanned');

  // 3b. 候选 Delivery 表 1 秒正超期展示“不到 0.001 小时”与精确 title（不显示“0 小时”）
  const oneSec = 1 / 3600;
  const tinyDelTree = React.createElement(RCC.Delivery, {
    data: {
      summary: { state: 'available', overdue_count: 1, known_overdue_count: 1, total_tardiness_hours: oneSec, known_tardiness_hours: oneSec, known_due_count: 1, batch_count: 1, due_eligible_count: 1, unknown_due_count: 0, excluded_due_count: 0, invalid_due_count: 0, closed_out_batch_count: 0, completed_actual_batch_count: 0 },
      issues: [], items_complete: true,
      items: [{
        batch_ref: ref(31), batch_id: 'B-TINY', part_no: 'P1', part_label: '阀体', quantity: 10,
        operation_count: 1, scheduled_operation_count: 1, ordinary_unscheduled_operation_count: 0, deferred_operation_count: 0,
        due_date: '2026-10-20', due_state: 'specified', due_issue: null,
        planned_finish: '2026-10-21T00:00:01', partial_planned_finish: null,
        completion_state: 'complete', delivery_source: 'planned', risk: 'overdue', delay_hours: oneSec,
        last_operations: [], issues: [], delay_diagnosis: diag,
      }],
    },
    onLast: () => {}, busy: false, onDiagnosisTarget: () => {},
  });
  const tinyCandEl = walk(tinyDelTree).find(n => n.type === 'small' && text(n).trim() === '不到 0.001 小时');
  assert.ok(tinyCandEl, '候选 Delivery 表 1 秒正超期应展示“不到 0.001 小时”');
  assert.equal(tinyCandEl.props.title, String(oneSec) + ' 小时', '候选 Delivery 表保留完整精确 title');

  const batchTree = React.createElement(RCA.Batches, {
    data: {
      baseline: { available: false },
      before_metrics: { overdue_count: { closed_out_batch_count: 0, completed_actual_batch_count: 0 } },
      metrics: { overdue_count: { closed_out_batch_count: 0, completed_actual_batch_count: 0 } },
      batches: [{
        batch_ref: ref(30), batch_id: 'B1', part_label: '阀体', delay_delta_hours: null, delivery_comparable: true,
        before: null,
        after: {
          due_date: '2026-10-20', due_state: 'specified', due_issue: null,
          completion_state: 'complete', delivery_source: 'planned',
          planned_finish: '2026-10-21T06:30:00', partial_planned_finish: null,
          ordinary_unscheduled_operation_count: 0, deferred_operation_count: 0,
          last_operations: [], delay_diagnosis: diag,
        },
      }],
    },
    onBatch: () => {}, onLast: () => {}, busy: false, onDiagnosisTarget: t => clicked.push(t),
  });
  const batchText = text(batchTree, true);
  assert.ok(batchText.includes('超期核对') && batchText.includes(diag.summary), '候选 Batches 表展示超期核对');
  assert.ok(!/[0-9a-f]{48}/i.test(batchText), '候选 Batches 表可见正文零 48-hex 泄露');
}

// 4. 排产方案对比（RunDecisionDetails.BatchList + BatchChain 双侧）
{
  const { React, mod } = loadContext(['RunDecisionDetails.jsx'], {
    'RunCandidateControls.jsx': { ErrorBox: () => null },
    'RunDecisionExport.jsx': { Export: () => null },
    'RunOperationEffort.jsx': { Effort: () => null, Standard: () => null, occupiedResources: () => [] },
    'RunDecisionAPI.js': { detailScope: (_r, q) => q, decisionDetails: () => Promise.resolve(null) },
  });
  const RDD = mod('RunDecisionDetails.jsx');
  const afterDiag = makeDiagnosis({ summary: '当前查看预计超期 4 小时。' });
  const beforeDiag = makeDiagnosis({ summary: '固定对照预计超期 2 小时。' });
  const batchRow = {
    batch_ref: ref(40), batch_id: 'B1', part_no: 'P1', part_label: '阀体', quantity: 10,
    priority: 'normal', color_tier: 'orange', is_pinned: false, still_overdue: true, due_date_changed: false,
    attribution_kind: 'plan_difference', reason_code: null, machine_change_count: 0,
    due_date: '2026-10-20', due_state: 'specified', due_issue: null, slack_hours: -4,
    finish_delta_hours: 2, delay_delta_hours: 2, delivery_comparable: true,
    operation_change_count: 1, operation_unknown_count: 0, change_kinds: ['later'],
    drill: { selected: null, reference: null },
    before: {
      completion_state: 'complete', delivery_source: 'planned', operation_count: 2, scheduled_operation_count: 2,
      ordinary_unscheduled_operation_count: 0, deferred_operation_count: 0,
      planned_finish: '2026-10-21T02:00:00', partial_planned_finish: null,
      risk: 'overdue', delay_hours: 2, delay_diagnosis: beforeDiag,
    },
    after: {
      completion_state: 'complete', delivery_source: 'planned', operation_count: 2, scheduled_operation_count: 2,
      ordinary_unscheduled_operation_count: 0, deferred_operation_count: 0,
      planned_finish: '2026-10-21T04:00:00', partial_planned_finish: null,
      risk: 'overdue', delay_hours: 4, delay_diagnosis: afterDiag,
    },
  };
  const liveBatchState = { entries: new Map(), errors: new Set() };
  const listTree = React.createElement(RDD.BatchList, {
    data: { baseline: { state: 'available' }, items: [batchRow] },
    difference: false, selectedRef: ref(40), onSelect: () => {}, onPinBatch: () => {}, onPinAndReplan: () => {},
    pinBusy: false, stale: false, liveBatchState,
  });
  assert.ok(text(listTree, true).includes('当前查看预计超期 4 小时。'), '决策 BatchList 展示当前侧摘要');

  const chainTree = React.createElement(RDD.BatchChain, {
    result: {
      meta: { snapshot_ref: 's'.repeat(32) },
      data: {
        run: { run_ref: ref(1) },
        baseline: { state: 'available' },
        scope: { comparison_mode: 'candidates', resource_view: 'selected_batches', selected_candidate_ref: ref(2), reference: { candidate_ref: ref(3) } },
      },
    },
    stale: false, batch: batchRow, difference: false, defaultChangeKind: 'all', query: {}, onQuery: () => {},
    onDrill: () => {}, batchDrill: () => {}, onDiagnosisTarget: () => {},
    onPinBatch: () => {}, onPinAndReplan: () => {}, pinBusy: false, liveBatchState,
    onRefreshPinActions: () => {}, headingRef: { current: null }, enabled: false,
  });
  const chainText = text(chainTree, true);
  assert.ok(chainText.includes('当前查看超期核对') && chainText.includes('当前查看预计超期 4 小时。'), 'BatchChain 展示当前侧超期核对');
  assert.ok(chainText.includes('固定对照超期核对') && chainText.includes('固定对照预计超期 2 小时。'), 'BatchChain 同时展示对照侧超期核对');
  assert.ok(!/[0-9a-f]{48}/i.test(chainText), '决策 BatchChain 可见正文零 48-hex 泄露');
}

// 5. 值班台（DashboardPanels.Detail + navigationTarget('process') + DashboardCandidatePanels.Batches + DashboardAnalysisPanels）
{
  const { React, mod } = loadContext(['DashboardPanels.jsx', 'DashboardCandidatePanels.jsx', 'DashboardAnalysisPanels.jsx'], {
    'DashboardEvidence.jsx': { Evidence: ({ source }) => React.createElement('div', { 'data-evidence-only': true }, JSON.stringify(source)) },
    'DashboardTimeline.jsx': () => null,
    'DashboardAnalysisAPI.js': { read: () => Promise.resolve(null), isMachineTask: () => false },
  });
  const DP = mod('DashboardPanels.jsx');
  const DCP = mod('DashboardCandidatePanels.jsx');
  assert.equal(DP.navigationTarget({ view: 'process', context: { source: 'production', kind: 'machine', entity_ref: ref(3) }, enabled: true }), '基础资料', '值班台导航白名单认可 process 视图');

  const diag = makeDiagnosis();
  const navCalls = [];
  const detailTree = React.createElement(DP.Detail, {
    item: {
      item_ref: ref(50), category: 'delivery', subject: 'B1',
      risk: { code: 'overdue', active: true, message: '预计超期 6.5 小时' },
      handling: { status: 'new', owner: '', deadline: '', action: '', note: '', history_count: 0, evidence_ref: null, completed_at: null, deadline_overdue: false },
      source: { plan_ref: ref(1), batch_ref: ref(10) },
      navigation: [],
      delay_diagnosis: diag,
    },
    busy: false, onHandle: () => {}, onHistory: () => {}, onClose: () => {},
    navigate: (target, origin) => navCalls.push({ target, origin }),
  });
  const detailText = text(detailTree, true);
  assert.ok(detailText.includes(diag.summary) && detailText.includes(diag.suggestion), '值班台 Detail 独立渲染 DelayDiagnosisPanel');
  const evidenceEl = walk(detailTree).find(n => n.props && n.props['data-evidence-only']);
  assert.ok(evidenceEl, '值班台 Detail 必须渲染 Evidence 依据区（防 vacuously true）');
  const evidenceText = text(evidenceEl);
  assert.ok(evidenceText.includes(ref(1)) && evidenceText.includes(ref(10)), 'Evidence 依据区应渲染真实 source 字段');
  assert.ok(!evidenceText.includes('delay_diagnosis'), 'delay_diagnosis 绝不混入 source / Evidence');
  walk(detailTree).find(n => n.type === 'button' && text(n) === '查看设备资料').props.onClick({ currentTarget: {} });
  assert.equal(navCalls.length, 1);
  assert.equal(navCalls[0].target.view, 'process');

  const cmpBatchesTree = React.createElement(DCP.Batches, {
    data: {
      baseline: { available: false },
      summary: { before: { closed_out_batch_count: 0, completed_actual_batch_count: 0 }, after: { closed_out_batch_count: 0, completed_actual_batch_count: 0 } },
      batches: [{
        batch_ref: ref(10), batch_id: 'B1', part_label: '阀体', color_tier: 'red', is_pinned: false, still_overdue: false,
        due_date_changed: false, attribution_kind: 'plan_difference', reason_code: null, machine_change_count: 0,
        delay_delta_hours: null, delivery_comparable: true, before: null,
        after: {
          priority: 'normal', due_date: '2026-10-20', due_state: 'specified', due_issue: null,
          completion_state: 'complete', delivery_source: 'planned', planned_finish: '2026-10-21T06:30:00', partial_planned_finish: null,
          ordinary_unscheduled_operation_count: 0, deferred_operation_count: 0, risk: 'overdue', delay_hours: 6.5,
          delay_diagnosis: diag,
        },
      }],
    },
    selected: null, disabled: false, onSelect: () => {},
  });
  assert.ok(text(cmpBatchesTree, true).includes(diag.summary), '值班台候选对比批次表展示摘要');

  const analysisResponse = {
    meta: { snapshot_ref: 's'.repeat(32) },
    data: {
      plan: { plan_ref: ref(1) },
      issues: [],
      pagination: { total: 1, number: 1, pages: 1, size: 20 },
      resources: [],
      pressure: { state: 'available' },
      tasks: [],
      deliveries: [{
        batch_ref: ref(10), batch_id: 'B1', part_label: '阀体', priority: 'urgent',
        due_date: '2026-10-20', due_state: 'specified', due_issue: null,
        completion_state: 'complete', delivery_source: 'planned', planned_finish: '2026-10-21T06:30:00',
        partial_planned_finish: null, unscheduled_operation_count: 0,
        ordinary_unscheduled_operation_count: 0, deferred_operation_count: 0,
        risk: 'overdue', delay_hours: 6.5, delay_diagnosis: diag,
      }],
    },
  };
  const { React: R2, mod: mod2 } = loadContext(['DashboardAnalysisPanels.jsx'], {
    'DashboardTimeline.jsx': () => null,
    'DashboardAnalysisAPI.js': { read: () => Promise.resolve(analysisResponse), isMachineTask: () => false },
    'shared/session/query.js': { useQuery: () => ({ result: analysisResponse, shown: analysisResponse, loading: false, error: null }) },
  });
  const DAP = mod2('DashboardAnalysisPanels.jsx');
  const analysisTree = R2.createElement(DAP.Workspace, {
    data: { plan: { plan_ref: ref(1) } }, snapshotRef: 's'.repeat(32), category: 'delivery',
    selected: null, disabled: false, onSelect: () => {}, onCompare: () => {}, navigate: () => {}, ownedIssues: [],
  });
  assert.ok(text(analysisTree, true).includes(diag.summary), '值班台分析影响批次表展示摘要');
}

// 6. 试调工作区（TrialResults）与纯前端导出（TrialExport.js 4 列）
{
  const { React, mod } = loadContext(['TrialResults.jsx', 'TrialExport.js'], {
    'TrialControls.jsx': {
      number: v => String(v), timeLabel: v => String(v),
      Button: ({ children, ...p }) => React.createElement('button', p, children),
      Tabs: () => null, ErrorBox: () => null, Overlaps: () => null, Issues: () => null,
      Table: ({ label, rows, columns }) => React.createElement('table', { 'aria-label': label },
        React.createElement('thead', {}, React.createElement('tr', {}, columns.map(([h]) => React.createElement('th', { key: h }, h)))),
        React.createElement('tbody', {}, rows.map((r, i) => React.createElement('tr', { key: i }, columns.map(([h, fn]) => React.createElement('td', { key: h }, fn(r))))))
      ),
    },
    'RunOperationEffort.jsx': { Effort: () => null, hoursPair: () => '' },
    'TrialAdoptionHistoryState.js': { readTabEntry: () => null, readWriteError: () => null, subscribe: () => () => {}, clear: () => {}, remember: () => {} },
    'TrialViewState.js': { useView: () => ({ value: { result_tab: 'delivery' }, change: () => {} }), Notice: () => null },
    'TrialGantt.jsx': { resourceNames: () => () => 'M1', drawableResourceLanes: () => ({ machine: new Set(), operator: new Set() }) },
    'TrialAdoptionHistory.jsx': () => null,
  });
  const TrialResults = mod('TrialResults.jsx');
  const TrialExport = mod('TrialExport.js').default;
  const activeDiag = makeDiagnosis({
    summary: '预计超期 3 小时，车床 M1 占用',
    explanation: '已确认：车床 M1 占用 3 小时，含逗号测试',
    gap_text: '无',
    suggestion: '核对 M1 安排',
    check_targets: [
      {
        label: '查看设备资料',
        view: 'process',
        context: { source: 'production', kind: 'machine', entity_ref: ref(3) },
        locate_board: false,
        enabled: true,
        reason: null,
      },
      {
        label: '查看批次资料',
        view: 'batches',
        context: { entity_ref: ref(62) },
        locate_board: false,
        enabled: true,
        reason: null,
      },
    ],
  });
  const staleBeforeDiag = makeDiagnosis({ summary: '原计划诊断绝不可串到已退出试调行' });
  const deliverySummary = {
    state: 'available', overdue_count: 1, total_tardiness_hours: 3, known_overdue_count: 1, known_tardiness_hours: 3,
    known_due_count: 1, unknown_due_count: 0, due_eligible_count: 2, excluded_due_count: 0, invalid_due_count: 0,
    closed_out_batch_count: 0, completed_actual_batch_count: 0,
  };
  const trialData = {
    name: '急单试调', status: 'editing', draft_ref: ref(60), scenario_ref: null, updated_at: '2026-10-20T08:00:00',
    base: { plan_ref: ref(1) }, base_identity: { kind: 'official', display_name: '十月计划', version: 2 },
    task_count: 1, tasks: [{ task_ref: ref(61), batch_ref: ref(62) }], unplanned_operations: [], change_history: [],
    validation: { constraints_status: 'valid', issues: [] },
    capacity: { resources: [] },
    impact_summary: { red: 1, orange: 0, yellow: 0, green: 1, neutral: 1 },
    comparison: {
      changeovers: 2, before_delivery_summary: deliverySummary, delivery_summary: deliverySummary,
      preparation_common: { closed_out_operations: [] },
    },
    impacts: [
      {
        batch_ref: ref(62), batch_id: 'B1', part_name: '阀体', part_label: '阀体', quantity: 10, priority: 'urgent',
        color_tier: 'red', is_pinned: false, still_overdue: false, due_date_changed: false,
        attribution_kind: 'plan_difference', reason_code: null, machine_change_count: 0,
        due_date: '2026-10-20', due_state: 'specified', due_issue: null,
        old_finish_at: '2026-10-20T16:00:00', new_finish_at: '2026-10-21T03:00:00',
        shift_hours: 11, comparable: true, op_changes_state: 'complete', op_changed: 1, op_total: 2,
        before: { completion_state: 'complete', delivery_source: 'planned', planned_finish: '2026-10-20T16:00:00', partial_planned_finish: null, ordinary_unscheduled_operation_count: 0, deferred_operation_count: 0, risk: 'on_time', delay_hours: 0, delay_diagnosis: null },
        after: { completion_state: 'complete', delivery_source: 'planned', planned_finish: '2026-10-21T03:00:00', partial_planned_finish: null, ordinary_unscheduled_operation_count: 0, deferred_operation_count: 0, risk: 'overdue', delay_hours: 3, delay_diagnosis: activeDiag },
      },
      {
        batch_ref: ref(63), batch_id: 'B2', part_name: '端盖', part_label: '端盖', quantity: 5, priority: 'normal',
        color_tier: 'green', is_pinned: false, still_overdue: false, due_date_changed: false,
        attribution_kind: 'plan_difference', reason_code: null, machine_change_count: 0,
        due_date: '2026-10-25', due_state: 'specified', due_issue: null,
        old_finish_at: '2026-10-20T12:00:00', new_finish_at: '2026-10-20T12:00:00',
        shift_hours: 0, comparable: true, op_changes_state: 'complete', op_changed: 0, op_total: 1,
        before: { completion_state: 'complete', delivery_source: 'planned', planned_finish: '2026-10-20T12:00:00', partial_planned_finish: null, ordinary_unscheduled_operation_count: 0, deferred_operation_count: 0, risk: 'on_time', delay_hours: 0, delay_diagnosis: null },
        after: { completion_state: 'complete', delivery_source: 'planned', planned_finish: '2026-10-20T12:00:00', partial_planned_finish: null, ordinary_unscheduled_operation_count: 0, deferred_operation_count: 0, risk: 'on_time', delay_hours: 0, delay_diagnosis: null },
      },
      {
        batch_ref: ref(64), batch_id: 'B3', part_name: '退出批', part_label: '退出批', quantity: 2, priority: 'normal',
        color_tier: 'neutral', is_pinned: false, still_overdue: false, due_date_changed: false,
        attribution_kind: 'site_deviation', reason_code: null, machine_change_count: null,
        due_date: '2026-10-19', due_state: 'specified', due_issue: null,
        old_finish_at: '2026-10-20T10:00:00', new_finish_at: null,
        shift_hours: null, comparable: false, op_changes_state: 'unavailable', op_changed: 0, op_total: 1,
        before: { completion_state: 'complete', delivery_source: 'planned', planned_finish: '2026-10-20T10:00:00', partial_planned_finish: null, ordinary_unscheduled_operation_count: 0, deferred_operation_count: 0, risk: 'overdue', delay_hours: 10, delay_diagnosis: staleBeforeDiag },
        after: null,
      },
    ],
  };

  const trialNavCalls = [];
  const resultsTree = React.createElement(TrialResults.Results, {
    data: trialData, adoptions: 0, onSelect: () => {}, onFocusGantt: () => {},
    onNavigate: (view, ctx, opts) => trialNavCalls.push({ view, ctx, opts }),
  });
  const resultsText = text(resultsTree, true);
  assert.ok(resultsText.includes(activeDiag.summary), '试调批次对比表展示当前侧诊断摘要');
  assert.ok(!resultsText.includes(staleBeforeDiag.summary), 'after === null 已退出试调批次绝不展示 before 诊断');
  assert.ok(!/[0-9a-f]{48}/i.test(resultsText), '试调批次对比表可见正文零 48-hex 泄露');
  const trialProcBtn = walk(resultsTree).find(n => n.type === 'button' && text(n) === '查看设备资料');
  const trialBatchBtn = walk(resultsTree).find(n => n.type === 'button' && text(n) === '查看批次资料');
  assert.ok(trialProcBtn && trialBatchBtn, '试调诊断面板渲染受控 check_targets 跳转按钮');
  trialProcBtn.props.onClick({ currentTarget: {} });
  trialBatchBtn.props.onClick({ currentTarget: {} });
  assert.equal(trialNavCalls.length, 2, 'TrialResults 直传 onNavigate(view, context)');
  assert.equal(trialNavCalls[0].view, 'process');
  assert.deepEqual(trialNavCalls[0].ctx, activeDiag.check_targets[0].context);
  assert.equal(trialNavCalls[0].opts, undefined);
  assert.equal(trialNavCalls[1].view, 'batches');
  assert.deepEqual(trialNavCalls[1].ctx, activeDiag.check_targets[1].context);
  assert.equal(trialNavCalls[1].opts, undefined);

  // 6b. 试调批次对比表 1 秒正超期展示“不到 0.001”（不带单位、不显示 0 / 0.00）且保留精确 title，空态保真“暂无数据”/“不适用”
  const oneSec = 1 / 3600;
  const tinyTrialData = {
    ...trialData,
    impacts: [
      { ...trialData.impacts[0], batch_ref: ref(65), batch_id: 'B-TINY', after: { ...trialData.impacts[0].after, delay_hours: oneSec } },
      { ...trialData.impacts[0], batch_ref: ref(66), batch_id: 'B-NULL', after: { ...trialData.impacts[0].after, risk: 'unknown', delay_hours: null, delay_diagnosis: null } },
      { ...trialData.impacts[0], batch_ref: ref(67), batch_id: 'B-UNSPEC', due_state: 'unspecified', after: { ...trialData.impacts[0].after, risk: 'not_applicable', delay_hours: null, delay_diagnosis: null } },
    ],
  };
  const tinyTrialTree = React.createElement(TrialResults.Results, {
    data: tinyTrialData, adoptions: 0, onSelect: () => {}, onFocusGantt: () => {}, onNavigate: () => {},
  });
  const tinyTrialSpan = walk(tinyTrialTree).find(n => n.type === 'span' && text(n).trim() === '不到 0.001');
  assert.ok(tinyTrialSpan, '试调批次对比表 1 秒正超期应展示“不到 0.001”');
  assert.equal(tinyTrialSpan.props.title, String(oneSec), '试调批次对比表不重复单位并保留完整精确 title');
  const tinyTrialTds = walk(tinyTrialTree).filter(n => n.type === 'td').map(n => text(n).trim());
  assert.ok(tinyTrialTds.includes('暂无数据'), '试调 delay_hours=null 保留“暂无数据”');
  assert.ok(tinyTrialTds.includes('不适用'), '试调 due_state=unspecified 保留“不适用”');

  const exported = TrialExport.csv(trialData);
  assert.equal(exported.filename, '方案试调对比.csv');
  const lines = exported.text.replace(/^\uFEFF/, '').trim().split('\r\n').map(parseCsvLine);
  const hdr = lines[0];
  assert.deepEqual(hdr.slice(-4), ['超期概况', '已确认情况与可能线索', '资料缺项', '建议先核对'], 'TrialExport.csv 末尾 4 列表头逐字锁死');
  assert.deepEqual(lines[1].slice(-4), [activeDiag.summary, activeDiag.explanation, activeDiag.gap_text, activeDiag.suggestion], '超期批直出后端四段文本');
  assert.deepEqual(lines[2].slice(-4), ['', '', '', ''], '按期批四列留空');
  assert.deepEqual(lines[3].slice(-4), ['', '', '', ''], '已退出试调批（after===null）四列留空，绝不串用 before');
}

// 7. ReportCatalog 超期报表详情折叠区与宿主导航连接（真实 DTO 键 batch_label + 忙碌锁）
{
  const diag = makeDiagnosis();
  const catalogResponse = {
    meta: { snapshot_ref: 's'.repeat(32) },
    data: {
      columns: [{ key: 'batch_label', label: '批次' }, { key: 'delay_summary', label: '超期概况' }],
      rows: [{ batch_ref: ref(70), batch_label: 'B-01', part_name: '阀体', delay_summary: diag.summary, delay_diagnosis: diag }],
      data_gaps: [],
      scope: {},
      page: { number: 1, size: 10, pages: 1, total: 1, sort: [{ field: 'batch_label', direction: 'asc' }] },
    },
  };
  let queryState = { result: catalogResponse, shown: catalogResponse, loading: false, error: null };
  const { React, mod } = loadContext(['ReportCatalog.jsx'], {
    'ReportControls.jsx': { Button: ({ children, ...p }) => React.createElement('button', p, children), ErrorBox: () => null, Page: () => null },
    'ReportTable.jsx': { Table: () => React.createElement('div', { 'data-report-table': true }) },
    'ReportAPI.js': { catalog: () => Promise.resolve(catalogResponse), download: () => Promise.resolve({ filename: 'x.xlsx' }) },
    'shared/session/query.js': { useQuery: () => queryState },
  });
  const Catalog = mod('ReportCatalog.jsx').default;
  const navClicks = [];
  const catTree = React.createElement(Catalog, {
    scope: { source: 'production', plan_ref: ref(1) },
    snapshot: 's'.repeat(32),
    parentBusy: false,
    onNavigate: target => navClicks.push(target),
  });
  const catText = text(catTree, true);
  assert.ok(catText.includes('超期核对明细（本页 1 批）') && catText.includes(diag.summary), '超期报表渲染独立折叠超期核对明细');
  assert.ok(!/[0-9a-f]{48}/i.test(catText), '超期报表可见正文零 48-hex 泄露');
  const h4s = walk(catTree).filter(n => n.type === 'h4' && text(n).includes('B-01'));
  assert.equal(h4s.length, 1, '超期报表折叠项 <h4> 必须消费真实公开字段 batch_label（B-01）');
  assert.ok(text(h4s[0]).includes('B-01') && text(h4s[0]).includes('阀体'), '<h4> 显示 batch_label · part_name');

  const panelEl = walk(catTree).find(n => n.props && n.props['data-delay-diagnosis-panel']);
  assert.ok(panelEl, '超期报表折叠区渲染 DelayDiagnosisPanel');
  const targetButtons = walk(panelEl).filter(n => n.type === 'button');
  assert.equal(targetButtons.length, 3, '传入 onNavigate 后渲染全部 check_targets 按钮');
  assert.equal(targetButtons[0].props.disabled, false, '就绪时启用的 check_target 按钮可点击');
  targetButtons[0].props.onClick({ currentTarget: {} });
  targetButtons[1].props.onClick({ currentTarget: {} });
  targetButtons[2].props.onClick({ currentTarget: {} });
  assert.deepEqual(navClicks.map(t => t.view), ['gantt', 'process', 'outsourcing'], 'ReportCatalog 就绪时点击 3 个受控 check_targets 均回调宿主 onNavigate');

  // 父报表忙碌（parentBusy=true）时锁住旧 shown 的全部跳转按钮
  const busyParentTree = React.createElement(Catalog, {
    scope: { source: 'production', plan_ref: ref(1) },
    snapshot: 's'.repeat(32),
    parentBusy: true,
    onNavigate: target => navClicks.push(target),
  });
  const busyParentBtns = walk(walk(busyParentTree).find(n => n.props && n.props['data-delay-diagnosis-panel'])).filter(n => n.type === 'button');
  assert.equal(busyParentBtns.length, 3);
  assert.ok(busyParentBtns.every(btn => btn.props.disabled === true), 'parentBusy 期间所有 check_targets 按钮必须 disabled');

  // 本表刷新/翻页读取进行中（loading=true, result=null, shown=旧结果）时 actionLocked=true，所有跳转按钮 disabled
  queryState = { result: null, shown: catalogResponse, loading: true, error: null };
  const refreshingTree = React.createElement(Catalog, {
    scope: { source: 'production', plan_ref: ref(1) },
    snapshot: 's'.repeat(32),
    parentBusy: false,
    onNavigate: target => navClicks.push(target),
  });
  const refreshingBtns = walk(walk(refreshingTree).find(n => n.props && n.props['data-delay-diagnosis-panel'])).filter(n => n.type === 'button');
  assert.equal(refreshingBtns.length, 3);
  assert.ok(refreshingBtns.every(btn => btn.props.disabled === true), '本表刷新/翻页期间所有 check_targets 按钮必须 disabled');

  // ReportWorkspace 将 ReportCatalog 的 onNavigate 转发至 onNav 并附带 return_to 与 locateBoard
  const wsResponse = {
    meta: { snapshot_ref: 's'.repeat(32), as_of: '2026-10-20T08:00:00' },
    data: {
      plan: { plan_ref: ref(1), display_name: '十月计划', version: 2 },
      scope: { source: 'production', plan_ref: ref(1) },
      topic: 'delivery',
      page: { number: 1, size: 10, pages: 1, total: 1, sort: [{ field: 'batch_label', direction: 'asc' }] },
      summary: {},
      rows: [],
      choices: {},
      data_gaps: [],
      exports: { url: '/api/workbench/v1/reports/export' },
    },
  };
  let capturedCatalogProps = null;
  const wsNavCalls = [];
  const ws = loadContext(['ReportWorkspace.jsx'], {
    'ReportControls.jsx': { Scope: () => null, Tabs: () => null, Sort: () => null, Page: () => null, Button: ({ children, ...p }) => React.createElement('button', p, children), ErrorBox: () => null },
    'ReportTable.jsx': { Table: () => null, Metrics: () => null },
    'ReportAPI.js': {
      scope: s => s || { source: 'production' },
      topics: ['delivery'],
      table: () => ({ topic: 'delivery', page: 1, size: 10, sort: 'batch_label', direction: 'asc' }),
      sorts: { delivery: ['batch_label'] },
      topicLabels: { delivery: '交付' },
      filterScope: s => ({ source: s.source }),
      requestScope: s => ({ source: s.source, plan_ref: s.plan_ref }),
      read: () => Promise.resolve(wsResponse),
    },
    'WorkbenchCaption.jsx': { useCaption: () => {} },
    'ReviewCharts.jsx': () => null,
    'ReportEvidence.jsx': { NoFeedback: () => null },
    'ReportDetail.jsx': () => null,
    'ReportCatalog.jsx': props => { capturedCatalogProps = props; return React.createElement('div', { 'data-catalog-stub': true }); },
    'shared/session/query.js': { useQuery: () => ({ result: wsResponse, shown: wsResponse, loading: false, error: null }) },
  });
  const ReportWorkspace = ws.mod('ReportWorkspace.jsx').default;
  ws.React.createElement(ReportWorkspace, {
    mode: 'reports',
    initialContext: { catalogOpen: true },
    onNav: (view, context, options) => wsNavCalls.push({ view, context, options }),
  });
  assert.ok(capturedCatalogProps && typeof capturedCatalogProps.onNavigate === 'function', 'ReportWorkspace 必须向 ReportCatalog 传入 onNavigate');
  capturedCatalogProps.onNavigate(diag.check_targets[0]);
  capturedCatalogProps.onNavigate(diag.check_targets[1]);
  assert.equal(wsNavCalls.length, 2);
  assert.equal(wsNavCalls[0].view, 'gantt');
  assert.equal(wsNavCalls[0].context.plan_ref, ref(1));
  assert.equal(wsNavCalls[0].context.selected_task_ref, ref(2));
  assert.equal(wsNavCalls[0].context.return_to.view, 'reports');
  assert.equal(wsNavCalls[0].context.return_to.context.catalogOpen, true);
  assert.equal(wsNavCalls[0].options && wsNavCalls[0].options.locateBoard, true);
  assert.equal(wsNavCalls[1].view, 'process');
  assert.equal(wsNavCalls[1].options, undefined);
}

// 8. RunCandidateWorkspace + RunCandidateGantt：view='delay' 跳甘特保人员轴 + view='gantt' 页内切人员轴与重复定位
{
  function createStatefulHarness(files, stubs = {}) {
    const instances = new Map();
    const layoutEffects = [];
    const passiveEffects = [];
    let current = null;
    let idSeq = 0;

    const domNodes = new Map();
    function ensureDomNode(keyPath) {
      let node = domNodes.get(keyPath);
      if (!node) {
        node = {
          scrollTop: 0, scrollLeft: 0, clientWidth: 800, clientHeight: 300,
          focus() {}, scrollIntoView() {}, contains: () => false, querySelector: () => null,
          getBoundingClientRect: () => ({ left: 0, top: 0, width: 800, height: 300 }),
          getContext: () => ({
            clearRect() {}, save() {}, restore() {}, fillRect() {}, strokeRect() {},
            beginPath() {}, moveTo() {}, lineTo() {}, stroke() {}, fillText() {},
            setLineDash() {}, measureText: () => ({ width: 0 }),
          }),
        };
        domNodes.set(keyPath, node);
      }
      return node;
    }

    function renderNode(type, props, keyPath) {
      if (typeof type !== 'function') {
        const nextProps = { ...(props || {}) };
        if (nextProps.ref && typeof nextProps.ref === 'object' && nextProps.ref.current === null) {
          nextProps.ref.current = ensureDomNode(keyPath);
        }
        if (nextProps.children !== undefined) nextProps.children = renderTree(nextProps.children, keyPath);
        return { type, props: nextProps };
      }
      let inst = instances.get(keyPath);
      if (!inst || inst.type !== type) {
        inst = { type, states: [], refs: [], memos: [], effects: [], layoutEffects: [] };
        instances.set(keyPath, inst);
      }
      inst.cursor = { state: 0, ref: 0, memo: 0, effect: 0, layout: 0 };
      const prev = current;
      current = inst;
      let rendered;
      try {
        rendered = type(props || {});
      } finally {
        current = prev;
      }
      return renderTree(rendered, keyPath);
    }

    function renderTree(node, pathPrefix) {
      if (node === null || node === undefined || node === false || typeof node !== 'object') return node;
      if (Array.isArray(node)) {
        return node.map((child, idx) => renderTree(child, pathPrefix + '/' + (child && child.key != null ? 'k:' + child.key : idx)));
      }
      if (typeof node.type === 'function') {
        const keySeg = node.key != null ? 'k:' + node.key : (node.type.name || 'fn');
        return renderNode(node.type, node.props, pathPrefix + '/' + keySeg);
      }
      return renderNode(node.type, node.props, pathPrefix + '/' + String(node.type));
    }

    const React = {
      Fragment: 'fragment',
      createElement(type, props, ...children) {
        const flat = children.flat(Infinity).filter(v => v !== null && v !== undefined && v !== false);
        const key = props && props.key !== undefined ? props.key : null;
        const nextProps = { ...(props || {}) };
        delete nextProps.key;
        if (flat.length === 1) nextProps.children = flat[0];
        else if (flat.length > 1) nextProps.children = flat;
        return { type, key, props: nextProps };
      },
      cloneElement: (el, extra) => ({ ...el, props: { ...el.props, ...extra } }),
      Children: { map: (c, fn) => (c == null ? [] : (Array.isArray(c) ? c : [c]).map(fn)) },
      useId: () => ':sf-' + (++idSeq) + ':',
      useState(init) {
        const inst = current, idx = inst.cursor.state++;
        if (!(idx in inst.states)) inst.states[idx] = typeof init === 'function' ? init() : init;
        const set = next => {
          inst.states[idx] = typeof next === 'function' ? next(inst.states[idx]) : next;
        };
        return [inst.states[idx], set];
      },
      useReducer(reducer, init) {
        const inst = current, idx = inst.cursor.state++;
        if (!(idx in inst.states)) inst.states[idx] = init;
        const dispatch = action => { inst.states[idx] = reducer(inst.states[idx], action); };
        return [inst.states[idx], dispatch];
      },
      useRef(init) {
        const inst = current, idx = inst.cursor.ref++;
        if (!(idx in inst.refs)) inst.refs[idx] = { current: init };
        return inst.refs[idx];
      },
      useMemo(fn, deps) {
        const inst = current, idx = inst.cursor.memo++;
        const prev = inst.memos[idx];
        const same = prev && deps && prev.deps && prev.deps.length === deps.length && deps.every((d, i) => Object.is(d, prev.deps[i]));
        if (same) return prev.value;
        const value = fn();
        inst.memos[idx] = { value, deps };
        return value;
      },
      useCallback: fn => fn,
      useEffect(fn, deps) {
        const inst = current, idx = inst.cursor.effect++;
        const prev = inst.effects[idx];
        const same = prev && deps && prev.deps && prev.deps.length === deps.length && deps.every((d, i) => Object.is(d, prev.deps[i]));
        if (!same) {
          inst.effects[idx] = { deps };
          passiveEffects.push(fn);
        }
      },
      useLayoutEffect(fn, deps) {
        const inst = current, idx = inst.cursor.layout++;
        const prev = inst.layoutEffects[idx];
        const same = prev && deps && prev.deps && prev.deps.length === deps.length && deps.every((d, i) => Object.is(d, prev.deps[i]));
        if (!same) {
          inst.layoutEffects[idx] = { deps };
          layoutEffects.push(fn);
        }
      },
      useContext: ctx => ctx && ctx._currentValue,
    };

    const snapshots = [];
    const ctx = vm.createContext({
      React,
      window: {},
      document: { activeElement: null, documentElement: {} },
      ResizeObserver: class { observe() {} disconnect() {} },
      MutationObserver: class { observe() {} disconnect() {} },
      getComputedStyle: () => ({ getPropertyValue: () => '' }),
      requestAnimationFrame: () => 0,
      cancelAnimationFrame: () => {},
      matchMedia: () => ({ matches: false, addEventListener: () => {}, removeEventListener: () => {} }),
      addEventListener: () => {},
      removeEventListener: () => {},
      console,
      Math, Number, String, Boolean, Array, Object, JSON, Set, Map, Date, RegExp, Error, TypeError, RangeError,
      __wbStubs: {
        'shared/ui/icons.jsx': { WorkbenchIcon: () => null, TransferIcon: () => null },
        'WorkbenchGuards.js': { subscribe: () => () => {}, useDirtyGuard: () => {} },
        'WorkbenchPageContext.jsx': {
          usePageLocate: () => ({ unlockSidebar: () => {}, locateBoard: false, scrollRestored: true, consumeLocateBoard: () => {}, savedScroll: () => false }),
          useSnapshot: (state, active) => { if (active) snapshots.push(JSON.parse(JSON.stringify(state))); },
        },
        'shared/session/query.js': {
          usePendingRead: () => {},
          hasPendingReads: () => false,
          useQuery(fetcher, deps, opts = {}) {
            const enabled = opts.enabled !== false;
            const keep = opts.keep;
            const slot = React.useRef(null);
            if (!slot.current) {
              slot.current = { deps: null, pending: null, state: { result: null, shown: null, loading: false, error: null }, kept: null };
            }
            const cur = slot.current;
            const [, setRev] = React.useState(0);
            const changed = !cur.deps || cur.deps.length !== deps.length || deps.some((d, i) => !Object.is(d, cur.deps[i]));
            if (!enabled) {
              cur.deps = null;
              cur.pending = null;
              cur.state = { result: null, shown: null, loading: false, error: null };
            } else if (changed) {
              cur.deps = deps.slice();
              cur.pending = null;
              const res = fetcher({ aborted: false });
              if (res && typeof res.__pending === 'function') {
                const resolved = res.__pending();
                if (resolved !== null && resolved !== undefined) {
                  if (keep !== undefined) cur.kept = { keep, result: resolved };
                  cur.state = { result: resolved, shown: resolved, loading: false, error: null };
                } else {
                  cur.pending = res.__pending;
                  const keptShown = keep !== undefined && cur.kept && cur.kept.keep === keep ? cur.kept.result : null;
                  cur.state = { result: null, shown: keptShown, loading: true, error: null };
                }
              } else {
                const val = res || null;
                if (val !== null && keep !== undefined) cur.kept = { keep, result: val };
                cur.state = { result: val, shown: val, loading: false, error: null };
              }
            } else if (cur.pending) {
              const resolved = cur.pending();
              if (resolved !== null && resolved !== undefined) {
                cur.pending = null;
                if (keep !== undefined) cur.kept = { keep, result: resolved };
                cur.state = { result: resolved, shown: resolved, loading: false, error: null };
              }
            }
            return {
              ...cur.state,
              reload: () => { cur.deps = null; cur.pending = null; setRev(v => v + 1); },
            };
          },
        },
        'shared/session/async-action.js': { useAsyncAction: () => ({ busy: false, error: null, notice: '', run: () => {}, cancel: () => {}, clear: () => {} }) },
        'shared/ui/detail-stack.js': { useDetailStack: () => () => false },
        'WorkbenchCaption.jsx': { useCaption: () => {} },
        'WorkbenchControls.jsx': { Pager: () => null, EmptyState: ({ title }) => React.createElement('div', {}, title), usePrintLayout: () => false },
        'GanttPresentationUI.jsx': {
          ExpandableFrame: ({ render }) => render({ expanded: false, toggle: () => {} }),
          Axis: () => null,
        },
        'GanttGraphLayer.jsx': { Controls: () => null, Lines: () => null, bucketPaths: () => [] },
        'PlanGantt.jsx': {
          PlanSegmentUI: ({ value, options, onChange, label }) => React.createElement('div', { 'data-axis-mode': value, 'aria-label': label },
            options.map(([k, textLabel]) => React.createElement('button', { key: k, 'data-axis-option': k, 'aria-pressed': value === k, onClick: () => onChange(k) }, textLabel))),
        },
        ...stubs,
      },
    });
    ctx.window = ctx;
    const built = compile({ sources: files.map(readSrc), check_combined: false });
    for (const out of built.outputs) vm.runInContext(out.code, ctx, { filename: out.path });

    function flush(renderFn, rounds = 6) {
      let tree;
      for (let i = 0; i < rounds; i++) {
        layoutEffects.length = 0;
        passiveEffects.length = 0;
        tree = renderTree(renderFn(), 'root');
        const toRun = [...layoutEffects.splice(0), ...passiveEffects.splice(0)];
        if (!toRun.length) break;
        for (const fn of toRun) fn();
      }
      return tree;
    }

    return { ctx, React, mod: name => ctx.__wbRuntime.getModule(name), flush, snapshots };
  }

  const runRef = ref(801), candRef = ref(802), batchRef = ref(803);
  const rowRef = ref(804), opRef = ref(805), machineRef = ref(806), operatorRef = ref(807), otherMachineRef = ref(808);
  const operatorTarget = {
    label: '在候选甘特查看人员安排',
    view: 'gantt',
    context: {
      run_ref: runRef,
      candidate_ref: candRef,
      selected_row_ref: rowRef,
      operation_ref: opRef,
      resource_kind: 'operator',
      resource_ref: operatorRef,
    },
    locate_board: true,
    enabled: true,
    reason: null,
  };
  const diag = makeDiagnosis({ check_targets: [operatorTarget] });

  const taskRow = {
    row_ref: rowRef, operation_ref: opRef, batch_ref: batchRef, batch_label: 'B-80', part_label: '阀体',
    sequence: 10, process_label: '车削', piece_id: null, quantity: 10, batch_quantity: 10,
    due_date: '2026-10-20', due_state: 'specified', due_issue: null,
    start: '2026-10-21T08:00:00', end: '2026-10-21T12:00:00', source: 'internal', retention_reason: 'none',
    machine: { ref: machineRef, label: 'M1' },
    operator: { ref: operatorRef, label: 'OP1' },
    supplier: null,
    occupied_machine_refs: [machineRef],
    occupied_operator_refs: [operatorRef],
    occupied_segments: [],
    data_gaps: [],
    execution_at_generation: null,
    operation_effort: null,
  };
  const workspaceResponse = {
    meta: { snapshot_ref: 's'.repeat(32), as_of: '2026-10-20T08:00:00' },
    warnings: [],
    data: {
      reference: false,
      candidate: { run_ref: runRef, candidate_ref: candRef, label: '方案 1', status: 'completed' },
      generation: {
        run_ref: runRef, accepted_at: '2026-10-20T08:00:00', finished_at: '2026-10-20T08:01:00',
        input: { start_date: '2026-10-20', end_date: '2026-10-25', search_depth_tier: 'standard', material_strategy: 'none', ready_check: false, hold_window: null, missing_resource_policy: 'skip', completed_policy: 'keep' },
        algorithm: { mode_label: '自动', strategy_label: '综合', primary_objective: 'tardiness', target_objectives: ['tardiness'], representative_objectives: ['tardiness'], first_found_seq: 1, origin: { search_objective: 'tardiness', phase: 'search', strategy: 'default', dispatch_mode: 'auto', dispatch_rule: null } },
        baseline: { version: null, captured_at: null, captured_task_count: null },
      },
      blocked_reasons: [],
      time_scope: { range_start: null, range_end: null },
      batch_ref: null,
      candidate_task_count: 1,
      task_count: 1,
      unplanned_operation_count: 0,
      tasks: [taskRow],
      unplanned_operations: [],
      gantt_graph: { state: 'unavailable', nodes: [], critical_task_refs: [], critical_edges: [] },
      delivery_risks: {
        state: 'available',
        summary: {
          state: 'available', overdue_count: 1, known_overdue_count: 1, total_tardiness_hours: 6.5, known_tardiness_hours: 6.5,
          known_due_count: 1, batch_count: 1, due_eligible_count: 1, unknown_due_count: 0, excluded_due_count: 0, invalid_due_count: 0,
          closed_out_batch_count: 0, completed_actual_batch_count: 0,
        },
        issues: [],
        items_complete: true,
        items: [{
          batch_ref: batchRef, batch_id: 'B-80', part_no: 'P80', part_label: '阀体', quantity: 10,
          operation_count: 1, scheduled_operation_count: 1, ordinary_unscheduled_operation_count: 0, deferred_operation_count: 0,
          due_date: '2026-10-20', due_state: 'specified', due_issue: null,
          planned_finish: '2026-10-21T12:00:00', partial_planned_finish: null,
          completion_state: 'complete', delivery_source: 'planned', risk: 'overdue', delay_hours: 6.5,
          last_operations: [{ row_ref: rowRef, sequence: 10, process_label: '车削', piece_id: null }],
          issues: [],
          delay_diagnosis: diag,
        }],
      },
    },
  };
  const analysisResponse = {
    meta: { snapshot_ref: 'a'.repeat(32) },
    data: {
      run_ref: runRef,
      candidate_ref: candRef,
      batch_count: 1,
      baseline: { available: false, comparison_available: false, reason: { message: '无原正式计划' } },
      operations: { operation_count: 1, changed_operation_refs: [] },
      before_metrics: { overdue_count: { state: 'not_applicable', value: null, closed_out_batch_count: 0, completed_actual_batch_count: 0 } },
      metrics: {
        overdue_count: { state: 'available', value: 1, known_subtotal: 1, unknown_count: 0, total_count: 1, closed_out_batch_count: 0, completed_actual_batch_count: 0 },
        total_tardiness_hours: { state: 'available', value: 6.5, known_subtotal: 6.5, unknown_count: 0, total_count: 1 },
        changed_operation_count: { state: 'available', value: 0, known_subtotal: 0, unknown_count: 0, total_count: 1 },
        machine_change_count: { state: 'available', value: 0, known_subtotal: 0, unknown_count: 0, total_count: 1 },
      },
      delivery_metric_deltas: {},
      batches: [{
        batch_ref: batchRef, batch_id: 'B-80', part_label: '阀体', delay_delta_hours: null, delivery_comparable: true,
        before: null,
        after: {
          due_date: '2026-10-20', due_state: 'specified', due_issue: null,
          completion_state: 'complete', delivery_source: 'planned',
          planned_finish: '2026-10-21T12:00:00', partial_planned_finish: null,
          ordinary_unscheduled_operation_count: 0, deferred_operation_count: 0,
          last_operations: [{ row_ref: rowRef, sequence: 10, process_label: '车削', piece_id: null }],
          delay_diagnosis: diag,
        },
      }],
    },
  };

  function makeWorkspaceHarness(handlers = {}) {
    const workspaceCalls = [];
    const analysisCalls = [];
    const baselineStubs = handlers.baseline
      ? { 'RunBaselineAPI.js': { read: (data, signal) => handlers.baseline(data, signal) } }
      : {
          'RunBaselineControls.jsx': {
            useBaseline: () => ({ enabled: false, result: null, retainedResult: null, toggle: () => {} }),
            Toggle: () => null, Source: () => null, Panel: () => null,
          },
        };
    const h = createStatefulHarness(['RunCandidateWorkspace.jsx'], {
      'RunOperationEffort.jsx': { Detail: () => null },
      'GanttRouteList.jsx': () => null,
      'RunDecisionComparison.jsx': { comparisonReturn: () => null, Workspace: () => null },
      ...baselineStubs,
      'RunCandidateAPI.js': {
        catalog: () => null,
        workspace: (cRef, scope, signal) => {
          workspaceCalls.push({ candidateRef: cRef, scope: { ...(scope || {}) }, signal });
          return handlers.workspace ? handlers.workspace(cRef, scope || {}, signal) : workspaceResponse;
        },
        checkRange: () => {},
      },
      'RunCandidateAnalysisAPI.js': {
        analysis: (cRef, signal) => {
          analysisCalls.push({ candidateRef: cRef, signal });
          return handlers.analysis ? handlers.analysis(cRef, signal) : analysisResponse;
        },
        adoptions: () => null,
      },
      'RunDecisionAPI.js': { referenceWorkspace: () => workspaceResponse },
    });
    return { ...h, workspaceCalls, analysisCalls };
  }

  // 8a. view='delay' 点击 target.view='gantt'（含人员资源轴）必须走 onNavigate 且不吞 resource_kind/resource_ref
  {
    const h = makeWorkspaceHarness();
    const RunCandidateWorkspace = h.mod('RunCandidateWorkspace.jsx').default;
    const navCalls = [];
    const delayTree = h.flush(() => h.React.createElement(RunCandidateWorkspace, {
      view: 'delay',
      initialContext: { run_ref: runRef, candidate_ref: candRef },
      onNavigate: (view, context, options) => navCalls.push({ view, context, options }),
      renderAdoption: () => null,
      renderTrial: () => null,
      navigation: null,
      runHistoryReturn: { view: 'analysis', context: {} },
    }));
    const btn = walk(delayTree).find(n => n.type === 'button' && text(n).trim() === '在候选甘特查看人员安排');
    assert.ok(btn, '候选超期页（view=delay）渲染超期核对跳转按钮');
    btn.props.onClick({ currentTarget: {} });
    assert.equal(navCalls.length, 1, 'view=delay 点击 target.view=gantt 必须调用 onNavigate 切到甘特视图');
    assert.equal(navCalls[0].view, 'gantt');
    assert.equal(navCalls[0].context.resource_kind, 'operator', '跳转上下文保留 resource_kind=operator');
    assert.equal(navCalls[0].context.resource_ref, operatorRef, '跳转上下文保留 resource_ref');
    assert.equal(navCalls[0].context.selected_row_ref, rowRef, '跳转上下文保留 selected_row_ref');
    assert.equal(navCalls[0].context.return_to.view, 'delay', 'return_to 记录来源 delay 视图');
    assert.equal(navCalls[0].options && navCalls[0].options.locateBoard, true);
  }

  // 8b. view='gantt' 页内点击人员焦点：即使先前聚焦在另一台设备，也自动设置人员 resourceFocus 并将甘特切到人员轴（operator）
  {
    const h = makeWorkspaceHarness();
    const RunCandidateWorkspace = h.mod('RunCandidateWorkspace.jsx').default;
    const navCalls = [];
    const renderWorkspace = () => h.React.createElement(RunCandidateWorkspace, {
      view: 'gantt',
      initialContext: { run_ref: runRef, candidate_ref: candRef, candidate_tab: 'delivery', resource_kind: 'machine', resource_ref: otherMachineRef },
      onNavigate: (view, context, options) => navCalls.push({ view, context, options }),
      renderAdoption: () => null,
      renderTrial: () => null,
      navigation: null,
      runHistoryReturn: { view: 'analysis', context: {} },
    });
    const beforeTree = h.flush(renderWorkspace);
    const axisBefore = walk(beforeTree).find(n => n.props && n.props['data-axis-mode']);
    assert.equal(axisBefore.props['data-axis-mode'], 'machine', '初始聚焦设备轴时甘特为 machine');
    const btn = walk(beforeTree).find(n => n.type === 'button' && text(n).trim() === '在候选甘特查看人员安排');
    assert.ok(btn, 'view=gantt 交付风险页签渲染人员定位按钮');
    btn.props.onClick({ currentTarget: {} });
    const afterTree = h.flush(renderWorkspace);
    assert.equal(navCalls.length, 0, '同候选 view=gantt 页内跳转不触发跨页 onNavigate');
    const axisAfter = walk(afterTree).find(n => n.props && n.props['data-axis-mode']);
    assert.equal(axisAfter.props['data-axis-mode'], 'operator', '页内点击人员焦点后甘特自动切到 operator 人员轴');
    assert.ok(text(afterTree, true).replace(/\s+/g, '').includes('当前按指定人员查看安排'), '工作区同步更新为人员资源焦点，未被旧设备焦点覆盖清零');
  }

  // 8c. RunCandidateGantt 直接验证：设备轴→人员轴切换与重复点击同一人员焦点（重置 consumedFocus 再次滚入）
  {
    const g = createStatefulHarness(['RunCandidateGantt.jsx', 'RunCandidateModel.js'], {
      'RunBaselineControls.jsx': { Toggle: () => null, Source: () => null, Panel: () => null },
    });
    const RunCandidateGantt = g.mod('RunCandidateGantt.jsx').default;
    const RunCandidateModel = g.mod('RunCandidateModel.js').default;
    const GanttGraph = g.mod('GanttGraph.js').default;
    const prepared = RunCandidateModel.prepare(workspaceResponse.data);
    prepared.graph = GanttGraph.create(workspaceResponse.data.gantt_graph);

    const scrollNode = { clientWidth: 800, clientHeight: 200, scrollTop: 123, scrollLeft: 0 };
    let currentFocus = { ref: machineRef, kind: 'machine' };
    const renderGantt = () => g.React.createElement(RunCandidateGantt, {
      data: workspaceResponse.data,
      prepared,
      busy: false,
      canCompare: false,
      changedOps: new Set(),
      baseline: { enabled: false, result: null, retainedResult: null, toggle: () => {} },
      changedOnly: false,
      onChangedOnlyChange: () => {},
      query: '',
      onQuery: () => {},
      selected: null,
      selectedSegment: null,
      baselineSelected: null,
      locateRequest: null,
      onConsumeLocate: () => {},
      onLocateCandidate: () => {},
      scrollRestored: true,
      onConsumeCrossPageLocate: () => {},
      onSelect: () => {},
      onBaselineSelect: () => {},
      resourceFocus: currentFocus,
      subject: '候选',
      expanded: false,
      onToggleExpanded: () => {},
    });
    const attachScrollRef = tree => {
      const scrollEl = walk(tree).find(n => n.props && n.props['data-candidate-gantt-scroll']);
      if (scrollEl && scrollEl.props.ref) scrollEl.props.ref.current = scrollNode;
    };

    // 初次挂载在设备轴
    let tree = g.flush(() => { const el = renderGantt(); return el; }, 1);
    attachScrollRef(tree);
    tree = g.flush(renderGantt);
    assert.equal(walk(tree).find(n => n.props && n.props['data-axis-mode']).props['data-axis-mode'], 'machine');

    // 从设备轴切到人员轴
    scrollNode.scrollTop = 999;
    currentFocus = { ref: operatorRef, kind: 'operator' };
    tree = g.flush(renderGantt);
    assert.equal(walk(tree).find(n => n.props && n.props['data-axis-mode']).props['data-axis-mode'], 'operator', 'resourceFocus 换为 operator 时甘特自动切到人员轴');
    assert.equal(scrollNode.scrollTop, 0, '切到人员轴后滚入目标人员行');

    // 留在人员轴内手动滚走后，再次点击同一人员（mode 未变化，仅 resourceFocus 换新对象）：必须重置 consumedFocus 并再次滚回目标行
    scrollNode.scrollTop = 555;
    currentFocus = { ref: operatorRef, kind: 'operator' };
    tree = g.flush(renderGantt);
    assert.equal(walk(tree).find(n => n.props && n.props['data-axis-mode']).props['data-axis-mode'], 'operator');
    assert.equal(scrollNode.scrollTop, 0, '同轴重复点击同一人员时重置 consumedFocus 并再次滚入目标行');

    // 手动滚走并切回设备轴后，再次点击同一人员（传入新对象引用）：必须重新切回人员轴并再次滚回目标行
    walk(tree).find(n => n.props && n.props['data-axis-option'] === 'machine').props.onClick();
    tree = g.flush(renderGantt);
    assert.equal(walk(tree).find(n => n.props && n.props['data-axis-mode']).props['data-axis-mode'], 'machine');
    scrollNode.scrollTop = 777;
    currentFocus = { ref: operatorRef, kind: 'operator' };
    tree = g.flush(renderGantt);
    assert.equal(walk(tree).find(n => n.props && n.props['data-axis-mode']).props['data-axis-mode'], 'operator', '重复点击同一人员时重新切回人员轴');
    assert.equal(scrollNode.scrollTop, 0, '重复点击同一人员时重置 consumedFocus 并再次滚入目标行');
  }

  // 8d. 同一人员 O1 两段（第 0 段 08:00-10:00 actual、第 1 段 12:00-16:00 planned，目标 selected_segment_index: 1）：
  // batch_ref + 窄窗 08:00-10:00（第 0 段在窗内、第 1 段在窗外）点击人员焦点：
  // 绝不误命中窗内第 0 段，真实触发 A.workspace(candidateRef, {}, ...) 完整范围请求；
  // 完整候选返回后切到 operator 轴、聚焦 O1，且快照记住 selected_segment_index === 1、resource_kind === 'operator'、resource_ref === O1。
  {
    const sameOpMultiSegTask = {
      ...taskRow,
      start: '2026-10-21T08:00:00',
      end: '2026-10-21T16:00:00',
      machine: { ref: machineRef, label: 'Lathe 1' },
      operator: { ref: operatorRef, label: 'O1' },
      occupied_machine_refs: [machineRef],
      occupied_operator_refs: [operatorRef],
      occupied_segments: [
        {
          start: '2026-10-21T08:00:00', end: '2026-10-21T10:00:00', role: 'actual',
          machine: { ref: machineRef, label: 'Lathe 1' },
          operator: { ref: operatorRef, label: 'O1' },
        },
        {
          start: '2026-10-21T12:00:00', end: '2026-10-21T16:00:00', role: 'planned',
          machine: { ref: machineRef, label: 'Lathe 1' },
          operator: { ref: operatorRef, label: 'O1' },
        },
      ],
    };
    const narrowResponse = {
      ...workspaceResponse,
      meta: { snapshot_ref: 'n'.repeat(32), as_of: '2026-10-21T08:00:00' },
      data: {
        ...workspaceResponse.data,
        batch_ref: batchRef,
        time_scope: { range_start: '2026-10-21T08:00:00', range_end: '2026-10-21T10:00:00' },
        tasks: [sameOpMultiSegTask],
      },
    };
    const fullResponse = {
      ...workspaceResponse,
      meta: { snapshot_ref: 'f'.repeat(32), as_of: '2026-10-21T08:00:00' },
      data: {
        ...workspaceResponse.data,
        batch_ref: null,
        time_scope: { range_start: null, range_end: null },
        tasks: [sameOpMultiSegTask],
      },
    };
    const seg1OperatorTarget = {
      ...operatorTarget,
      context: { ...operatorTarget.context, selected_segment_index: 1 },
    };
    const narrowAnalysisResponse = {
      ...analysisResponse,
      data: {
        ...analysisResponse.data,
        batches: [{
          ...analysisResponse.data.batches[0],
          after: {
            ...analysisResponse.data.batches[0].after,
            delay_diagnosis: makeDiagnosis({ check_targets: [seg1OperatorTarget] }),
          },
        }],
      },
    };

    let fullQueryPhase = 'narrow'; // 'narrow' | 'loading' | 'full'
    const h = makeWorkspaceHarness({
      workspace: (_cRef, scope) => {
        if (scope.range_start) return narrowResponse;
        return { __pending: () => (fullQueryPhase === 'full' ? fullResponse : null) };
      },
      analysis: () => narrowAnalysisResponse,
    });
    const RunCandidateWorkspace = h.mod('RunCandidateWorkspace.jsx').default;
    const navCalls = [];
    const renderWorkspace = () => h.React.createElement(RunCandidateWorkspace, {
      view: 'gantt',
      initialContext: {
        run_ref: runRef,
        candidate_ref: candRef,
        batch_ref: batchRef,
        candidate_tab: 'delivery',
        range_start: '2026-10-21T08:00:00',
        range_end: '2026-10-21T10:00:00',
        query: 'B-80',
      },
      onNavigate: (view, context, options) => navCalls.push({ view, context, options }),
      renderAdoption: () => null,
      renderTrial: () => null,
      navigation: null,
      runHistoryReturn: { view: 'analysis', context: {} },
    });

    // 初始 batch_ref + 窄窗：真实 A.workspace 收到窄窗+单批 scope，甘特在设备轴
    const beforeTree = h.flush(renderWorkspace);
    assert.equal(h.workspaceCalls.length, 1, '首屏通过真实 fetcher 调用 A.workspace 一次');
    assert.deepEqual(h.workspaceCalls[0].scope, {
      range_start: '2026-10-21T08:00:00',
      range_end: '2026-10-21T10:00:00',
      batch_ref: batchRef,
    }, '首屏 A.workspace 必须收到真实 batch_ref + 窄窗 scope（防把 scope 改成 {} 的变异逃逸）');
    assert.equal(walk(beforeTree).find(n => n.props && n.props['data-axis-mode']).props['data-axis-mode'], 'machine');
    const opBtn = walk(beforeTree).find(n => n.type === 'button' && text(n).trim() === '在候选甘特查看人员安排');
    assert.ok(opBtn, '窄窗交付风险页签渲染“在候选甘特查看人员安排”按钮');

    // 点击带 selected_segment_index: 1 的人员焦点：虽第 0 段在窗内且同为 O1，仍不得误命中，目标段在窗外时必须完整重读 {}
    fullQueryPhase = 'loading';
    opBtn.props.onClick({ currentTarget: {} });
    const loadingTree = h.flush(renderWorkspace);
    assert.equal(navCalls.length, 0);
    assert.equal(h.workspaceCalls.length, 2, '第 1 段在窗外时必须触发二次 A.workspace 完整范围读取（不误命中窗内第 0 段）');
    assert.deepEqual(h.workspaceCalls[1].scope, {}, '目标段在窗外时扩窗后的 A.workspace 必须收到空对象完整范围 {}');
    assert.ok(!text(loadingTree, true).includes('完整保存范围中'), '加载中绝不在旧窄窗 shown 上抢跑报错');

    // 完整候选返回：切到 operator 轴、聚焦 O1、精确选中第 1 段并在快照记住全部定位字段
    fullQueryPhase = 'full';
    const fullTree = h.flush(renderWorkspace);
    assert.equal(walk(fullTree).find(n => n.props && n.props['data-axis-mode']).props['data-axis-mode'], 'operator', '完整范围返回后甘特自动切到 operator 人员轴');
    const fullVisible = text(fullTree, true).replace(/\s+/g, '');
    assert.ok(fullVisible.includes('当前按指定人员查看安排'), '工作区聚焦指定人员 O1');
    assert.ok(text(fullTree, false).includes(operatorRef), '资源焦点绑定到 O1 的永久编号');
    const selectedRow = walk(fullTree).find(n => n.props && n.props['data-row-ref'] === rowRef && n.props['aria-selected'] === true);
    assert.ok(selectedRow, '完整范围返回后目标工序 rowRef 被选中');
    const lastSnap = h.snapshots.at(-1);
    assert.ok(lastSnap, '必须记录有效页面快照');
    assert.equal(lastSnap.batch_ref, undefined, '完整重读后快照清掉单批 batch_ref');
    assert.equal(lastSnap.range_start, undefined, '完整重读后快照清掉窄窗 range_start');
    assert.equal(lastSnap.range_end, undefined, '完整重读后快照清掉窄窗 range_end');
    assert.equal(lastSnap.query, '', '完整重读后清掉遮蔽搜索词 query');
    assert.equal(lastSnap.selected_row_ref, rowRef, '快照记住 selected_row_ref');
    assert.equal(lastSnap.selected_segment_index, 1, '快照必须精确记住 selected_segment_index === 1（绝不退回 0）');
    assert.equal(lastSnap.resource_kind, 'operator', '快照必须记住 resource_kind === operator');
    assert.equal(lastSnap.resource_ref, operatorRef, '快照必须记住 resource_ref === O1');
    assert.ok(!fullVisible.includes('完整保存范围中'), '成功定位后无范围报错');
  }

  // 8e. batch_ref + 有效时间窗 10:00-16:00（目标第 2 段 12:00-16:00 在窗内）：
  // 点击人员焦点时仅从 scope 删掉 batch_ref，完整保留 range_start/range_end 与输入框值，清空遮挡 query，呈现异批竞争者 B-99，切人员轴并选中段 1。
  {
    const competingBatchRef = ref(820), competingRowRef = ref(821), competingOpRef = ref(822);
    const sameOpMultiSegTask = {
      ...taskRow,
      start: '2026-10-21T08:00:00',
      end: '2026-10-21T16:00:00',
      machine: { ref: machineRef, label: 'Lathe 1' },
      operator: { ref: operatorRef, label: 'O1' },
      occupied_machine_refs: [machineRef],
      occupied_operator_refs: [operatorRef],
      occupied_segments: [
        {
          start: '2026-10-21T08:00:00', end: '2026-10-21T10:00:00', role: 'actual',
          machine: { ref: machineRef, label: 'Lathe 1' },
          operator: { ref: operatorRef, label: 'O1' },
        },
        {
          start: '2026-10-21T12:00:00', end: '2026-10-21T16:00:00', role: 'planned',
          machine: { ref: machineRef, label: 'Lathe 1' },
          operator: { ref: operatorRef, label: 'O1' },
        },
      ],
    };
    const competingTask = {
      ...taskRow,
      row_ref: competingRowRef,
      operation_ref: competingOpRef,
      batch_ref: competingBatchRef,
      batch_label: 'B-99',
      start: '2026-10-21T10:00:00',
      end: '2026-10-21T12:00:00',
      machine: { ref: machineRef, label: 'Lathe 1' },
      operator: { ref: operatorRef, label: 'O1' },
      occupied_machine_refs: [machineRef],
      occupied_operator_refs: [operatorRef],
      occupied_segments: [],
    };
    const singleBatchWindowResponse = {
      ...workspaceResponse,
      meta: { snapshot_ref: 'b'.repeat(32), as_of: '2026-10-21T08:00:00' },
      data: {
        ...workspaceResponse.data,
        batch_ref: batchRef,
        time_scope: { range_start: '2026-10-21T10:00:00', range_end: '2026-10-21T16:00:00' },
        candidate_task_count: 2,
        task_count: 1,
        tasks: [sameOpMultiSegTask],
      },
    };
    const windowBothResponse = {
      ...workspaceResponse,
      meta: { snapshot_ref: 'c'.repeat(32), as_of: '2026-10-21T08:00:00' },
      data: {
        ...workspaceResponse.data,
        batch_ref: null,
        time_scope: { range_start: '2026-10-21T10:00:00', range_end: '2026-10-21T16:00:00' },
        candidate_task_count: 2,
        task_count: 2,
        tasks: [sameOpMultiSegTask, competingTask],
      },
    };
    const fullBothResponse = {
      ...workspaceResponse,
      meta: { snapshot_ref: 'd'.repeat(32), as_of: '2026-10-21T08:00:00' },
      data: {
        ...workspaceResponse.data,
        batch_ref: null,
        time_scope: { range_start: null, range_end: null },
        candidate_task_count: 2,
        task_count: 2,
        tasks: [sameOpMultiSegTask, competingTask],
      },
    };
    const seg1OperatorTarget = {
      ...operatorTarget,
      context: { ...operatorTarget.context, selected_segment_index: 1 },
    };
    const batchAnalysisResponse = {
      ...analysisResponse,
      data: {
        ...analysisResponse.data,
        batches: [{
          ...analysisResponse.data.batches[0],
          after: {
            ...analysisResponse.data.batches[0].after,
            delay_diagnosis: makeDiagnosis({ check_targets: [seg1OperatorTarget] }),
          },
        }],
      },
    };

    const h = makeWorkspaceHarness({
      workspace: (_cRef, scope) => (scope.batch_ref ? singleBatchWindowResponse : (scope.range_start ? windowBothResponse : fullBothResponse)),
      analysis: () => batchAnalysisResponse,
    });
    const RunCandidateWorkspace = h.mod('RunCandidateWorkspace.jsx').default;
    const renderWorkspace = () => h.React.createElement(RunCandidateWorkspace, {
      view: 'gantt',
      initialContext: {
        run_ref: runRef,
        candidate_ref: candRef,
        batch_ref: batchRef,
        range_start: '2026-10-21T10:00:00',
        range_end: '2026-10-21T16:00:00',
        query: 'B-80',
        candidate_tab: 'delivery',
      },
      onNavigate: () => {},
      renderAdoption: () => null,
      renderTrial: () => null,
      navigation: null,
      runHistoryReturn: { view: 'analysis', context: {} },
    });

    const beforeTree = h.flush(renderWorkspace);
    assert.equal(h.workspaceCalls.length, 1);
    assert.deepEqual(h.workspaceCalls[0].scope, {
      batch_ref: batchRef,
      range_start: '2026-10-21T10:00:00',
      range_end: '2026-10-21T16:00:00',
    }, '单批+时间窗工作区首屏同时携带 batch_ref 与 range_start/range_end');
    const opBtn = walk(beforeTree).find(n => n.type === 'button' && text(n).trim() === '在候选甘特查看人员安排');
    assert.ok(opBtn);

    opBtn.props.onClick({ currentTarget: {} });
    const afterTree = h.flush(renderWorkspace);
    assert.equal(h.workspaceCalls.length, 2, '单批视图点击资源焦点必须触发重读以呈现异批占用者');
    assert.deepEqual(h.workspaceCalls[1].scope, {
      range_start: '2026-10-21T10:00:00',
      range_end: '2026-10-21T16:00:00',
    }, '目标段在当前时间窗内时，仅解除 batch_ref 并完整保留 range_start/range_end（防退化为 resetScope）');
    assert.equal(walk(afterTree).find(n => n.props && n.props['data-axis-mode']).props['data-axis-mode'], 'operator');
    assert.ok(walk(afterTree).some(n => n.props && n.props['data-row-ref'] === competingRowRef), '解除单批筛选并清空 query 后异批占用工序 B-99 可见');
    const snap = h.snapshots.at(-1);
    assert.equal(snap.batch_ref, undefined, '快照不再保留单批 batch_ref');
    assert.equal(snap.range_start, '2026-10-21T10:00:00', '快照完整保留有效时间窗 range_start');
    assert.equal(snap.range_end, '2026-10-21T16:00:00', '快照完整保留有效时间窗 range_end');
    assert.equal(snap.query, '', '跨批资源核对清空遮蔽异批的搜索词 query');
    assert.equal(snap.selected_segment_index, 1, '快照精确保持 selected_segment_index === 1');
    assert.equal(snap.resource_kind, 'operator');
    assert.equal(snap.resource_ref, operatorRef);

    // 核验“读取范围”输入框保真保留 10:00-16:00，未被 resetScope 清空
    walk(afterTree).find(n => n.type === 'button' && text(n).trim() === '读取范围').props.onClick({ currentTarget: {} });
    const rangeOpenTree = h.flush(renderWorkspace);
    assert.equal(
      walk(rangeOpenTree).find(n => n.type === 'input' && n.props['aria-label'] === '候选读取开始').props.value,
      '2026-10-21T10:00:00',
      '部分解除单批后开始时间输入框保真',
    );
    assert.equal(
      walk(rangeOpenTree).find(n => n.type === 'input' && n.props['aria-label'] === '候选读取结束').props.value,
      '2026-10-21T16:00:00',
      '部分解除单批后结束时间输入框保真',
    );
  }

  // 8f. 正式计划 PlanWorkspace：同设备 M1 两段（第 0 段 actual 08:00-10:00、第 1 段 planned 12:00-16:00）：
  // 1) 完整计划下点击工序明确分段定位目标 selected_segment_index: 1 精确落到第 1 段（绝不退回 0），并保持当前甘特分组轴；
  // 2) 窄窗 08:00-10:00（第 0 段在窗内、第 1 段在窗外）点击 selected_segment_index: 1 触发完整计划读取，返回后精确落到第 1 段。
  {
    const planRef = ref(901), planTaskRef = ref(902), planOpRef = ref(903), planBatchRef = ref(904);
    const planMachineRef = ref(905), planOpPersonRef = ref(906);
    const planDiagTarget = {
      label: '在计划甘特定位工序（车削，第2段）',
      view: 'gantt',
      context: {
        plan_ref: planRef,
        selected_task_ref: planTaskRef,
        selected_segment_index: 1,
      },
      locate_board: true,
      enabled: true,
      reason: null,
    };
    const planDiag = makeDiagnosis({ check_targets: [planDiagTarget] });
    const planMultiSegTask = {
      task_ref: planTaskRef,
      plan_ref: planRef,
      operation_ref: planOpRef,
      batch_id: 'B-P1',
      sequence: 10,
      process_label: '车削',
      piece_id: null,
      quantity: 10,
      batch_quantity: 10,
      quantity_basis: 'run_admission',
      start: '2026-10-21T08:00:00',
      end: '2026-10-21T16:00:00',
      source: 'internal',
      machine_ref: planMachineRef,
      machine_label: 'M1',
      operator_ref: planOpPersonRef,
      operator_label: 'O1',
      supplier_label: null,
      retention_reason: 'none',
      occupied_segments: [
        {
          start: '2026-10-21T08:00:00', end: '2026-10-21T10:00:00', role: 'actual',
          machine: { ref: planMachineRef, label: 'M1' },
          operator: { ref: planOpPersonRef, label: 'O1' },
        },
        {
          start: '2026-10-21T12:00:00', end: '2026-10-21T16:00:00', role: 'planned',
          machine: { ref: planMachineRef, label: 'M1' },
          operator: { ref: planOpPersonRef, label: 'O1' },
        },
      ],
    };
    function makePlanResponse(rangeStart, rangeEnd, snapChar) {
      return {
        meta: { snapshot_ref: snapChar.repeat(32), as_of: '2026-10-21T08:00:00' },
        warnings: [],
        data: {
          plan: { plan_ref: planRef, display_name: '十月计划', version: 2, is_current_official: true },
          provenance: { source_kind: 'run_adoption', source_ref: ref(907), run_ref: ref(908), accepted_at: '2026-10-20T08:00:00', finished_at: '2026-10-20T08:05:00', adopted_at: '2026-10-20T08:10:00' },
          scope: { range_start: rangeStart, range_end: rangeEnd },
          time_scope: { range_start: rangeStart || '2026-10-21T08:00:00', range_end: rangeEnd || '2026-10-21T16:00:00' },
          plan_span: { start: '2026-10-21T08:00:00', end: '2026-10-21T16:00:00', end_inclusive: false },
          task_count: 1,
          tasks: [planMultiSegTask],
          resources: [
            { ref: planMachineRef, kind: 'machine', business_code: 'M1', label: 'M1' },
            { ref: planOpPersonRef, kind: 'operator', business_code: 'O1', label: 'O1' },
          ],
          gantt_graph: { state: 'available', nodes_complete: true, nodes: [], critical_task_refs: [], critical_edges: [] },
          projections: {
            baseline: { state: 'unavailable', items_complete: true, item_count: 0, items: [] },
            delivery_risks: {
              state: 'available',
              summary: { closed_out_batch_count: 0, completed_actual_batch_count: 0 },
              items: [{
                batch_ref: planBatchRef, batch_id: 'B-P1', part_no: 'P1', part_label: '阀体',
                due_date: '2026-10-20', due_state: 'specified', due_issue: null,
                completion_state: 'complete', delivery_source: 'planned',
                planned_finish: '2026-10-21T16:00:00', partial_planned_finish: null,
                risk: 'overdue', delay_hours: 16,
                unscheduled_operation_count: 0, ordinary_unscheduled_operation_count: 0, deferred_operation_count: 0,
                issues: [], delay_diagnosis: planDiag,
              }],
              issues: [],
            },
            occupancy: { state: 'available', resources: [], issues: [] },
            calendar: { state: 'available', resources: [], windows_complete: true, issues: [] },
          },
        },
      };
    }

    function makePlanHarness(workspaceHandler) {
      const planCalls = [];
      let latestGanttProps = null;
      const h = createStatefulHarness(['PlanWorkspace.jsx'], {
        'PlanCatalogUI.jsx': {
          Catalog: () => null,
          useCatalog: () => ({ defaultPlan: null, refresh: () => {}, followLatest: () => {} }),
        },
        'PlanExportUI.jsx': () => null,
        'GanttRouteList.jsx': () => null,
        'PlanGantt.jsx': {
          default: props => {
            latestGanttProps = props;
            return h.React.createElement('div', { 'data-plan-gantt-mode': props.mode, 'data-selected-seg': props.selected ? props.selected.segIndex : null });
          },
          PlanGanttSource: () => null,
          PlanSegmentUI: () => null,
        },
        'PlanAPI.js': {
          workspace: (pRef, scope, signal) => {
            planCalls.push({ planRef: pRef, scope: { ...(scope || {}) }, signal });
            return workspaceHandler(pRef, scope || {}, signal);
          },
        },
      });
      return { ...h, planCalls, getGanttProps: () => latestGanttProps };
    }

    // 8f-1: 完整计划下点击同设备 M1 第 1 段 -> 精确保持 selected_segment_index === 1
    {
      const fullPlanResp = makePlanResponse(null, null, 'p');
      const h = makePlanHarness(() => fullPlanResp);
      const PlanWorkspace = h.mod('PlanWorkspace.jsx').default;
      const renderPlan = () => h.React.createElement(PlanWorkspace, {
        view: 'gantt',
        initialContext: { plan_ref: planRef, selected_task_ref: planTaskRef, gantt_mode: 'batch' },
        renderTrial: () => null,
        navigation: null,
        onNavigate: () => {},
      });
      const tree = h.flush(renderPlan);
      assert.equal(h.planCalls.length, 1);
      assert.deepEqual(h.planCalls[0].scope, {});
      const btn = walk(tree).find(n => n.type === 'button' && text(n).trim() === '在计划甘特定位工序（车削，第2段）');
      assert.ok(btn, '正式计划详情面板渲染超期核对分段定位按钮');
      btn.props.onClick({ currentTarget: {} });
      h.flush(renderPlan);
      assert.equal(h.getGanttProps().mode, 'batch', '正式计划工序分段定位保持当前甘特分组轴');
      assert.equal(h.getGanttProps().selected.segIndex, 1, '完整计划下精确落到 selected_segment_index === 1（绝不退回 0）');
      assert.equal(h.snapshots.at(-1).selected_segment_index, 1, '正式计划快照保留 selected_segment_index === 1');
    }

    // 8f-2: 窄窗 08:00-10:00（第 0 段 actual 在窗内、第 1 段 planned 在窗外）点击 selected_segment_index: 1 -> 扩回完整计划并落到第 1 段
    {
      const narrowPlanResp = makePlanResponse('2026-10-21T08:00:00', '2026-10-21T10:00:00', 'q');
      const fullPlanResp = makePlanResponse(null, null, 'r');
      const h = makePlanHarness((_pRef, scope) => (scope.range_start ? narrowPlanResp : fullPlanResp));
      const PlanWorkspace = h.mod('PlanWorkspace.jsx').default;
      const renderPlan = () => h.React.createElement(PlanWorkspace, {
        view: 'gantt',
        initialContext: {
          plan_ref: planRef,
          selected_task_ref: planTaskRef,
          range_start: '2026-10-21T08:00:00',
          range_end: '2026-10-21T10:00:00',
          gantt_mode: 'batch',
        },
        renderTrial: () => null,
        navigation: null,
        onNavigate: () => {},
      });
      const beforeTree = h.flush(renderPlan);
      assert.equal(h.planCalls.length, 1);
      assert.deepEqual(h.planCalls[0].scope, {
        range_start: '2026-10-21T08:00:00',
        range_end: '2026-10-21T10:00:00',
      }, '正式计划窄窗首屏真实传递时间范围');
      const btn = walk(beforeTree).find(n => n.type === 'button' && text(n).trim() === '在计划甘特定位工序（车削，第2段）');
      assert.ok(btn);
      btn.props.onClick({ currentTarget: {} });
      h.flush(renderPlan);
      assert.equal(h.planCalls.length, 2, '第 1 段在窄窗外时绝不误命中窗内第 0 段，必须触发完整计划重读');
      assert.deepEqual(h.planCalls[1].scope, {}, '正式计划扩窗请求清空 range_start/range_end');
      assert.equal(h.getGanttProps().mode, 'batch', '完整计划返回后保持当前甘特分组轴');
      assert.equal(h.getGanttProps().selected.segIndex, 1, '完整计划返回后精确落到第 1 段（绝不退回 0）');
      assert.equal(h.snapshots.at(-1).selected_segment_index, 1, '扩窗落段后快照记住 selected_segment_index === 1');
      assert.equal(h.snapshots.at(-1).gantt_mode, 'batch', '扩窗落段后快照保持 gantt_mode === batch');
    }
  }

  // 8g. M6 pendingTarget 生命周期回归（Safety + Liveness）：
  // 窄窗触发 B2 范围外提示后，分别通过 (1) 主动点选 B1、(2) rangeSubmit 改范围、(3) lastOperation 立即命中 B1，
  // 随后点“完整候选”（resetScope），断言绝不复活选中旧目标 B2！
  {
    const b1BatchRef = ref(841), b1RowRef = ref(842), b1OpRef = ref(843);
    const b2BatchRef = ref(844), b2RowRef = ref(845), b2OpRef = ref(846);
    const taskB1 = {
      ...taskRow,
      row_ref: b1RowRef, operation_ref: b1OpRef, batch_ref: b1BatchRef, batch_label: 'B1',
      start: '2026-10-21T12:00:00', end: '2026-10-21T16:00:00',
    };
    const taskB2 = {
      ...taskRow,
      row_ref: b2RowRef, operation_ref: b2OpRef, batch_ref: b2BatchRef, batch_label: 'B2',
      start: '2026-10-21T18:00:00', end: '2026-10-21T20:00:00',
    };
    const b1DiagTarget = {
      label: '定位 B1 工序',
      view: 'gantt',
      context: { run_ref: runRef, candidate_ref: candRef, selected_row_ref: b1RowRef, operation_ref: b1OpRef },
      locate_board: true,
      enabled: true,
      reason: null,
    };
    function makeScopeResp(tasks, rangeStart, rangeEnd, snapChar) {
      return {
        ...workspaceResponse,
        meta: { snapshot_ref: snapChar.repeat(32), as_of: '2026-10-21T08:00:00' },
        data: {
          ...workspaceResponse.data,
          time_scope: { range_start: rangeStart, range_end: rangeEnd },
          candidate_task_count: 2,
          task_count: tasks.length,
          tasks,
        },
      };
    }
    const respEmptyNarrow = makeScopeResp([], '2026-10-21T08:00:00', '2026-10-21T10:00:00', 'e');
    const respMidWindow = makeScopeResp([taskB1], '2026-10-21T12:00:00', '2026-10-21T16:00:00', 'm');
    const respFullAll = makeScopeResp([taskB1, taskB2], null, null, 'a');
    const m6AnalysisResp = {
      ...analysisResponse,
      data: {
        ...analysisResponse.data,
        batches: [{
          ...analysisResponse.data.batches[0],
          after: {
            ...analysisResponse.data.batches[0].after,
            delay_diagnosis: makeDiagnosis({ check_targets: [b1DiagTarget] }),
          },
        }],
      },
    };
    const scopeRouter = (_cRef, scope) => {
      if (scope.range_start === '2026-10-21T08:00:00') return respEmptyNarrow;
      if (scope.range_start === '2026-10-21T12:00:00') return respMidWindow;
      return respFullAll;
    };

    // 子用例 1：12:00-16:00 窗外 B2 触发范围外提示 -> 主动点选 B1（select）-> 点“完整候选”（resetScope）-> 绝不复活 B2
    {
      const h = makeWorkspaceHarness({ workspace: scopeRouter, analysis: () => m6AnalysisResp });
      const RunCandidateWorkspace = h.mod('RunCandidateWorkspace.jsx').default;
      const renderWs = () => h.React.createElement(RunCandidateWorkspace, {
        view: 'gantt',
        initialContext: {
          run_ref: runRef, candidate_ref: candRef,
          range_start: '2026-10-21T12:00:00', range_end: '2026-10-21T16:00:00',
          selected_row_ref: b2RowRef, operation_ref: b2OpRef,
        },
        onNavigate: () => {}, renderAdoption: () => null, renderTrial: () => null,
        navigation: null, runHistoryReturn: { view: 'analysis', context: {} },
      });
      let tree = h.flush(renderWs);
      assert.ok(text(tree, true).includes('这道工序位于当前查看范围之外'), 'B2 在 12:00-16:00 窗外时触发范围外提示');
      assert.ok(walk(tree).find(n => n.type === 'button' && text(n).trim() === '完整保存范围定位'), 'pendingTarget=B2 时展示完整保存范围定位按钮');

      // 主动点选 B1（任务表详情按钮 -> select(taskB1, null)）
      const b1Row = walk(tree).find(n => n.props && n.props['data-row-ref'] === b1RowRef);
      assert.ok(b1Row, '12:00-16:00 窗内存在 B1 行');
      walk(b1Row).find(n => n.type === 'button').props.onClick({ currentTarget: {} });
      tree = h.flush(renderWs);
      assert.equal(walk(tree).find(n => n.props && n.props['data-row-ref'] === b1RowRef).props['aria-selected'], true, '主动点选后 B1 被选中');
      assert.equal(walk(tree).find(n => n.type === 'button' && text(n).trim() === '完整保存范围定位'), undefined, '主动点选 B1 清掉旧 pendingTarget 与范围外提示');
      assert.ok(!text(tree, true).includes('这道工序位于当前查看范围之外'), '主动点选 B1 必须清掉范围外错误正文（防单点变异删除 select 中 setRangeError(null)）');

      // 打开读取范围表单并点“完整候选”（resetScope）
      walk(tree).find(n => n.type === 'button' && text(n).trim() === '读取范围').props.onClick({ currentTarget: {} });
      tree = h.flush(renderWs);
      walk(tree).find(n => n.type === 'button' && text(n).trim() === '完整候选').props.onClick({ currentTarget: {} });
      tree = h.flush(renderWs);
      assert.deepEqual(h.workspaceCalls.at(-1).scope, {}, '点“完整候选”触发空范围完整读取');
      const b2RowAfter = walk(tree).find(n => n.props && n.props['data-row-ref'] === b2RowRef);
      assert.ok(b2RowAfter, '完整候选包含 B2 行');
      assert.notEqual(b2RowAfter.props['aria-selected'], true, '主动点选 B1 后再点完整候选，绝不复活选中旧目标 B2');
      assert.notEqual(h.snapshots.at(-1).selected_row_ref, b2RowRef, '快照中绝不复活 B2');
    }

    // 子用例 2：08:00-10:00 窗外 B2 触发范围外提示 -> 手动提交范围 12:00-16:00（rangeSubmit）-> 点“完整候选”（resetScope）-> 绝不复活 B2
    {
      const h = makeWorkspaceHarness({ workspace: scopeRouter, analysis: () => m6AnalysisResp });
      const RunCandidateWorkspace = h.mod('RunCandidateWorkspace.jsx').default;
      const renderWs = () => h.React.createElement(RunCandidateWorkspace, {
        view: 'gantt',
        initialContext: {
          run_ref: runRef, candidate_ref: candRef,
          range_start: '2026-10-21T08:00:00', range_end: '2026-10-21T10:00:00',
          selected_row_ref: b2RowRef, operation_ref: b2OpRef,
        },
        onNavigate: () => {}, renderAdoption: () => null, renderTrial: () => null,
        navigation: null, runHistoryReturn: { view: 'analysis', context: {} },
      });
      let tree = h.flush(renderWs);
      assert.ok(text(tree, true).includes('这道工序位于当前查看范围之外'), '08:00-10:00 窄窗触发 B2 范围外提示');

      // 打开读取范围表单，修改起止为 12:00-16:00 并提交（rangeSubmit）
      walk(tree).find(n => n.type === 'button' && text(n).trim() === '读取范围').props.onClick({ currentTarget: {} });
      tree = h.flush(renderWs);
      const startInput = walk(tree).find(n => n.type === 'input' && n.props['aria-label'] === '候选读取开始');
      const endInput = walk(tree).find(n => n.type === 'input' && n.props['aria-label'] === '候选读取结束');
      assert.ok(startInput && endInput);
      startInput.props.onChange({ target: { value: '2026-10-21 12:00' } });
      tree = h.flush(renderWs);
      walk(tree).find(n => n.type === 'input' && n.props['aria-label'] === '候选读取结束').props.onChange({ target: { value: '2026-10-21 16:00' } });
      tree = h.flush(renderWs);
      const form = walk(tree).find(n => n.type === 'form' && n.props.className === 'rc-range');
      form.props.onSubmit({ preventDefault() {} });
      tree = h.flush(renderWs);
      assert.deepEqual(h.workspaceCalls.at(-1).scope, {
        range_start: '2026-10-21T12:00:00',
        range_end: '2026-10-21T16:00:00',
      }, '手动提交范围向 A.workspace 传递 12:00-16:00');
      assert.ok(!text(tree, true).includes('这道工序位于当前查看范围之外'), '候选侧手动提交范围清掉旧 pendingTarget，不再弹出 B2 范围外提示');

      // 点“完整候选”（resetScope）-> 绝不复活 B2
      walk(tree).find(n => n.type === 'button' && text(n).trim() === '完整候选').props.onClick({ currentTarget: {} });
      tree = h.flush(renderWs);
      const b2RowAfter = walk(tree).find(n => n.props && n.props['data-row-ref'] === b2RowRef);
      assert.ok(b2RowAfter);
      assert.notEqual(b2RowAfter.props['aria-selected'], true, 'rangeSubmit 之后再点完整候选，绝不复活选中旧目标 B2');
    }

    // 子用例 3：12:00-16:00 窗外 B2 触发范围外提示 -> 页内诊断立即命中 B1（lastOperation）-> 点“完整候选”（resetScope）-> 绝不复活 B2
    {
      const h = makeWorkspaceHarness({ workspace: scopeRouter, analysis: () => m6AnalysisResp });
      const RunCandidateWorkspace = h.mod('RunCandidateWorkspace.jsx').default;
      const renderWs = () => h.React.createElement(RunCandidateWorkspace, {
        view: 'gantt',
        initialContext: {
          run_ref: runRef, candidate_ref: candRef, candidate_tab: 'delivery',
          range_start: '2026-10-21T12:00:00', range_end: '2026-10-21T16:00:00',
          selected_row_ref: b2RowRef, operation_ref: b2OpRef,
        },
        onNavigate: () => {}, renderAdoption: () => null, renderTrial: () => null,
        navigation: null, runHistoryReturn: { view: 'analysis', context: {} },
      });
      let tree = h.flush(renderWs);
      assert.ok(text(tree, true).includes('这道工序位于当前查看范围之外'));
      const b1Btn = walk(tree).find(n => n.type === 'button' && text(n).trim() === '定位 B1 工序');
      assert.ok(b1Btn);
      b1Btn.props.onClick({ currentTarget: {} });
      tree = h.flush(renderWs);
      assert.equal(walk(tree).find(n => n.props && n.props['data-row-ref'] === b1RowRef).props['aria-selected'], true, '页内诊断立即命中 B1');
      assert.equal(walk(tree).find(n => n.type === 'button' && text(n).trim() === '完整保存范围定位'), undefined, '页内命中 B1 清掉旧 pendingTarget');

      walk(tree).find(n => n.type === 'button' && text(n).trim() === '读取范围').props.onClick({ currentTarget: {} });
      tree = h.flush(renderWs);
      walk(tree).find(n => n.type === 'button' && text(n).trim() === '完整候选').props.onClick({ currentTarget: {} });
      tree = h.flush(renderWs);
      const b2RowAfter = walk(tree).find(n => n.props && n.props['data-row-ref'] === b2RowRef);
      assert.ok(b2RowAfter);
      assert.notEqual(b2RowAfter.props['aria-selected'], true, '页内命中 B1 后再点完整候选，绝不复活选中旧目标 B2');
    }

    // 子用例 4：12:00-16:00 窗外 B2 触发范围外提示 -> 选中正式参考基线泳道 data-baseline-lane（selectBaseline）->
    // 只读参考详情出现且范围外提示与定位按钮双双消失 -> 扩回完整候选范围（{}），B2 在全量数据中但绝不复活选中
    {
      const b1BaseRowRef = ref(847);
      const withBaselineMeta = resp => ({
        ...resp,
        data: {
          ...resp.data,
          generation: {
            ...resp.data.generation,
            baseline: { version: 1, captured_at: '2026-10-20T08:00:00', captured_task_count: 1 },
          },
        },
      });
      const respMidWithBaseline = withBaselineMeta(respMidWindow);
      const respFullWithBaseline = withBaselineMeta(respFullAll);
      const baselineAnalysisResp = {
        ...m6AnalysisResp,
        data: {
          ...m6AnalysisResp.data,
          baseline: { available: true, comparison_available: true, reason: null },
        },
      };
      const baselineReadResp = {
        meta: { snapshot_ref: 'b'.repeat(32) },
        warnings: [],
        data: {
          generation: { accepted_at: '2026-10-20T08:00:00' },
          baseline: { version: 1, captured_at: '2026-10-20T08:00:00', captured_task_count: 1, reason: null },
          execution_affected_count: 0,
          data_gaps: [],
          comparisons: [{
            operation_ref: b1OpRef,
            batch_ref: b1BatchRef,
            batch_label: 'B1',
            part_label: '阀体',
            sequence: 10,
            process_label: '车削',
            piece_id: null,
            status: 'matched',
            comparison_available: true,
            execution_affected: false,
            execution_at_generation: null,
            reasons: [],
            data_gaps: [],
            delta: { start_hours: 0, end_hours: 0, elapsed_hours: 0, machine_changed: false, operator_changed: false, supplier_changed: false },
            candidate: taskB1,
            baseline_segment: {
              row_ref: b1BaseRowRef,
              operation_ref: b1OpRef,
              batch_ref: b1BatchRef,
              start: '2026-10-21T12:00:00',
              end: '2026-10-21T16:00:00',
              elapsed_hours: 4,
              source: 'internal',
              machine: { ref: machineRef, label: 'M1' },
              operator: { ref: operatorRef, label: 'OP1' },
              supplier: null,
              occupied_machine_refs: [machineRef],
              occupied_operator_refs: [operatorRef],
              occupied_segments: [],
            },
          }],
        },
      };
      const h = makeWorkspaceHarness({
        workspace: (_cRef, scope) => (scope.range_start === '2026-10-21T12:00:00' ? respMidWithBaseline : respFullWithBaseline),
        analysis: () => baselineAnalysisResp,
        baseline: () => baselineReadResp,
      });
      const RunCandidateWorkspace = h.mod('RunCandidateWorkspace.jsx').default;
      const renderWs = () => h.React.createElement(RunCandidateWorkspace, {
        view: 'gantt',
        initialContext: {
          run_ref: runRef, candidate_ref: candRef,
          range_start: '2026-10-21T12:00:00', range_end: '2026-10-21T16:00:00',
          selected_row_ref: b2RowRef, operation_ref: b2OpRef,
        },
        onNavigate: () => {}, renderAdoption: () => null, renderTrial: () => null,
        navigation: null, runHistoryReturn: { view: 'analysis', context: {} },
      });
      let tree = h.flush(renderWs);
      assert.ok(text(tree, true).includes('这道工序位于当前查看范围之外'), '窄窗内 B2 挂起时显示范围外提示');
      assert.ok(walk(tree).find(n => n.type === 'button' && text(n).trim() === '完整保存范围定位'), '窄窗内 B2 挂起时显示定位按钮');

      // 开启“显示原安排”叠层并点击正式参考基线泳道 data-baseline-lane 触发 selectBaseline
      const showBaselineLabel = walk(tree).find(n => n.type === 'label' && text(n, true).includes('显示原安排'));
      assert.ok(showBaselineLabel, '可比较候选应渲染“显示原安排”开关');
      walk(showBaselineLabel).find(n => n.type === 'input' && n.props.type === 'checkbox').props.onChange({ target: { checked: true } });
      tree = h.flush(renderWs);
      assert.ok(text(tree, true).includes('这道工序位于当前查看范围之外'), '仅开启叠层不取消挂起的 B2 范围外提示');
      assert.ok(walk(tree).find(n => n.type === 'button' && text(n).trim() === '完整保存范围定位'), '仅开启叠层不取消挂起的定位按钮');

      const baselineLane = walk(tree).find(n => n.props && n.props['data-baseline-lane'] === true);
      assert.ok(baselineLane, '开启原安排叠层后必须渲染 data-baseline-lane 泳道');
      baselineLane.props.onClick({ clientX: 300, clientY: 14, currentTarget: {} });
      tree = h.flush(renderWs);
      const afterSelectText = text(tree, true);
      assert.ok(afterSelectText.includes('原安排详情（只读）') && afterSelectText.includes('原安排（只读）'), '点击 data-baseline-lane 后展示只读参考详情');
      assert.ok(!afterSelectText.includes('这道工序位于当前查看范围之外'), 'selectBaseline 必须清掉范围外提示（防单点变异注释 setRangeError(null)）');
      assert.equal(walk(tree).find(n => n.type === 'button' && text(n).trim() === '完整保存范围定位'), undefined, 'selectBaseline 必须清掉范围外定位按钮');

      // 扩回完整候选范围（请求 {}），断言 B2 在全量数据中但未被自动复活选中、页面未跳回 B2
      walk(tree).find(n => n.type === 'button' && text(n).trim() === '读取范围').props.onClick({ currentTarget: {} });
      tree = h.flush(renderWs);
      walk(tree).find(n => n.type === 'button' && text(n).trim() === '完整候选').props.onClick({ currentTarget: {} });
      tree = h.flush(renderWs);
      assert.deepEqual(h.workspaceCalls.at(-1).scope, {}, '点“完整候选”触发空范围 {} 完整读取');
      const b2RowAfter = walk(tree).find(n => n.props && n.props['data-row-ref'] === b2RowRef);
      assert.ok(b2RowAfter, '完整候选返回数据包含 B2 行');
      assert.notEqual(b2RowAfter.props['aria-selected'], true, 'selectBaseline 后再扩回完整候选，绝不自动复活选中旧目标 B2（防单点变异注释 setPendingTarget(null)）');
      assert.notEqual(h.snapshots.at(-1).selected_row_ref, b2RowRef, '快照中页面未跳回 B2');
    }
  }

  // 8h. R6-M1 / R7-N4 跨批两步探测契约：B1 单批 + 时间窗 08:00-13:00 下点击全方案对照中的异批 B2：
  // 1) B2 在窗内（11:00-12:00）：仅删除 batch_ref 保留时间窗与输入框（2 次读取），覆盖资源定位与普通工序定位（匹配搜索词保真）；
  // 2) B2 在窗外（15:00-17:00 资源定位；多段跨窗 12:00-12:30 实绩在窗内 + 15:00-17:00 第 2 段计划在窗外的普通分段定位）：
  //    先删 batch_ref 探测 → 确认目标/目标段不在 08:00-13:00 内 → 再自动 resetScope() 扩回 {}（3 次读取），并选中目标段。
  // 各用例单独传入一份符合 delay_diagnosis_nav.py 规则的诊断目标，不在同一 check_targets 中混放同段资源定位与已被抑制的同段通用定位。
  {
    const b1BatchRef = ref(861), b1RowRef = ref(862), b1OpRef = ref(863);
    const b2BatchRef = ref(864), b2InRowRef = ref(865), b2InOpRef = ref(866);
    const b2OutRowRef = ref(867), b2OutOpRef = ref(868);
    const b2CrossRowRef = ref(869), b2CrossOpRef = ref(870);
    const taskB1 = {
      ...taskRow,
      row_ref: b1RowRef, operation_ref: b1OpRef, batch_ref: b1BatchRef, batch_label: 'B-1',
      process_label: '铣削', start: '2026-10-21T08:00:00', end: '2026-10-21T10:00:00',
    };
    const taskB2In = {
      ...taskRow,
      row_ref: b2InRowRef, operation_ref: b2InOpRef, batch_ref: b2BatchRef, batch_label: 'B-2',
      process_label: '车削', start: '2026-10-21T11:00:00', end: '2026-10-21T12:00:00',
    };
    const taskB2Out = {
      ...taskRow,
      row_ref: b2OutRowRef, operation_ref: b2OutOpRef, batch_ref: b2BatchRef, batch_label: 'B-2',
      process_label: '车削', start: '2026-10-21T15:00:00', end: '2026-10-21T17:00:00',
    };
    const taskB2CrossWindow = {
      ...taskRow,
      row_ref: b2CrossRowRef, operation_ref: b2CrossOpRef, batch_ref: b2BatchRef, batch_label: 'B-2',
      process_label: '车削', start: '2026-10-21T12:00:00', end: '2026-10-21T17:00:00',
      machine: { ref: machineRef, label: 'Lathe 1' },
      operator: { ref: operatorRef, label: 'O1' },
      occupied_machine_refs: [machineRef],
      occupied_operator_refs: [operatorRef],
      occupied_segments: [
        {
          start: '2026-10-21T12:00:00', end: '2026-10-21T12:30:00', role: 'actual',
          machine: { ref: machineRef, label: 'Lathe 1' },
          operator: { ref: operatorRef, label: 'O1' },
        },
        {
          start: '2026-10-21T15:00:00', end: '2026-10-21T17:00:00', role: 'planned',
          machine: { ref: machineRef, label: 'Lathe 1' },
          operator: { ref: operatorRef, label: 'O1' },
        },
      ],
    };
    const allTasks = [taskB1, taskB2In, taskB2Out, taskB2CrossWindow];
    const b2InOperatorTarget = {
      label: '查看 B2 窗内人员安排',
      view: 'gantt',
      context: {
        run_ref: runRef, candidate_ref: candRef, selected_row_ref: b2InRowRef, operation_ref: b2InOpRef,
        resource_kind: 'operator', resource_ref: operatorRef,
      },
      locate_board: true, enabled: true, reason: null,
    };
    const b2InGenericTarget = {
      label: '定位 B2 窗内工序',
      view: 'gantt',
      context: {
        run_ref: runRef, candidate_ref: candRef, selected_row_ref: b2InRowRef, operation_ref: b2InOpRef,
      },
      locate_board: true, enabled: true, reason: null,
    };
    const b2OutOperatorTarget = {
      label: '查看 B2 窗外人员安排',
      view: 'gantt',
      context: {
        run_ref: runRef, candidate_ref: candRef, selected_row_ref: b2OutRowRef, operation_ref: b2OutOpRef,
        resource_kind: 'operator', resource_ref: operatorRef,
      },
      locate_board: true, enabled: true, reason: null,
    };
    const b2CrossSeg1GenericTarget = {
      label: '定位 B2 窗外第 2 段工序',
      view: 'gantt',
      context: {
        run_ref: runRef, candidate_ref: candRef, selected_row_ref: b2CrossRowRef, operation_ref: b2CrossOpRef,
        selected_segment_index: 1,
      },
      locate_board: true, enabled: true, reason: null,
    };
    const makeProbeAnalysisResp = target => ({
      ...analysisResponse,
      data: {
        ...analysisResponse.data,
        batch_count: 2,
        batches: [{
          ...analysisResponse.data.batches[0],
          batch_ref: b2BatchRef,
          batch_id: 'B-2',
          after: {
            ...analysisResponse.data.batches[0].after,
            last_operations: [{ row_ref: b2InRowRef, operation_ref: b2InOpRef, sequence: 10, process_label: '车削', piece_id: null }],
            delay_diagnosis: makeDiagnosis({ check_targets: [target] }),
          },
        }],
      },
    });
    let snapSeq = 0;
    const probeWorkspaceRouter = (_cRef, scope) => {
      const filtered = allTasks.filter(t => {
        if (scope.batch_ref && t.batch_ref !== scope.batch_ref) return false;
        if (scope.range_start && !(t.start < scope.range_end && t.end > scope.range_start)) return false;
        return true;
      });
      return {
        ...workspaceResponse,
        meta: { snapshot_ref: String(++snapSeq).padStart(32, '0'), as_of: '2026-10-21T08:00:00' },
        data: {
          ...workspaceResponse.data,
          batch_ref: scope.batch_ref || null,
          time_scope: { range_start: scope.range_start || null, range_end: scope.range_end || null },
          candidate_task_count: allTasks.length,
          task_count: filtered.length,
          tasks: filtered,
        },
      };
    };

    // 8h-1: B1 单批 + 08:00-13:00 窗点击异批 B2 窗内资源安排 -> 仅删 batch_ref 保时间窗与输入框（2 次读取）
    {
      const h = makeWorkspaceHarness({ workspace: probeWorkspaceRouter, analysis: () => makeProbeAnalysisResp(b2InOperatorTarget) });
      const RunCandidateWorkspace = h.mod('RunCandidateWorkspace.jsx').default;
      const renderWs = () => h.React.createElement(RunCandidateWorkspace, {
        view: 'gantt',
        initialContext: {
          run_ref: runRef, candidate_ref: candRef, batch_ref: b1BatchRef,
          range_start: '2026-10-21T08:00:00', range_end: '2026-10-21T13:00:00',
          query: 'B-1', candidate_tab: 'delivery',
        },
        onNavigate: () => {}, renderAdoption: () => null, renderTrial: () => null,
        navigation: null, runHistoryReturn: { view: 'analysis', context: {} },
      });
      const beforeTree = h.flush(renderWs);
      assert.equal(h.workspaceCalls.length, 1);
      walk(beforeTree).find(n => n.type === 'button' && text(n).trim() === '查看 B2 窗内人员安排').props.onClick({ currentTarget: {} });
      const afterTree = h.flush(renderWs);
      assert.equal(h.workspaceCalls.length, 2, '异批目标在窗内时仅需 2 次读取（不扩成完整范围）');
      assert.deepEqual(h.workspaceCalls[1].scope, {
        range_start: '2026-10-21T08:00:00',
        range_end: '2026-10-21T13:00:00',
      }, '仅删除 batch_ref，完整保留原时间窗');
      assert.equal(walk(afterTree).find(n => n.props && n.props['data-axis-mode']).props['data-axis-mode'], 'operator');
      assert.equal(walk(afterTree).find(n => n.props && n.props['data-row-ref'] === b2InRowRef).props['aria-selected'], true, '成功选中异批窗内目标 B2');
      const snap = h.snapshots.at(-1);
      assert.equal(snap.batch_ref, undefined);
      assert.equal(snap.range_start, '2026-10-21T08:00:00');
      assert.equal(snap.range_end, '2026-10-21T13:00:00');
      assert.equal(snap.query, '', '跨批资源安排定位清空遮蔽异批的旧搜索词');
      assert.equal(snap.resource_kind, 'operator');
      assert.equal(snap.resource_ref, operatorRef);
      assert.equal(snap.selected_row_ref, b2InRowRef);
      walk(afterTree).find(n => n.type === 'button' && text(n).trim() === '读取范围').props.onClick({ currentTarget: {} });
      const rangeTree = h.flush(renderWs);
      assert.equal(walk(rangeTree).find(n => n.type === 'input' && n.props['aria-label'] === '候选读取开始').props.value, '2026-10-21T08:00:00');
      assert.equal(walk(rangeTree).find(n => n.type === 'input' && n.props['aria-label'] === '候选读取结束').props.value, '2026-10-21T13:00:00');
    }

    // 8h-2: B1 单批 + 08:00-13:00 窗点击异批 B2 窗内普通工序定位（匹配搜索词 '车削'）-> 2 次读取，保时间窗、输入框与匹配搜索词
    {
      const h = makeWorkspaceHarness({ workspace: probeWorkspaceRouter, analysis: () => makeProbeAnalysisResp(b2InGenericTarget) });
      const RunCandidateWorkspace = h.mod('RunCandidateWorkspace.jsx').default;
      const renderWs = () => h.React.createElement(RunCandidateWorkspace, {
        view: 'gantt',
        initialContext: {
          run_ref: runRef, candidate_ref: candRef, batch_ref: b1BatchRef,
          range_start: '2026-10-21T08:00:00', range_end: '2026-10-21T13:00:00',
          query: '车削', candidate_tab: 'delivery',
        },
        onNavigate: () => {}, renderAdoption: () => null, renderTrial: () => null,
        navigation: null, runHistoryReturn: { view: 'analysis', context: {} },
      });
      const beforeTree = h.flush(renderWs);
      walk(beforeTree).find(n => n.type === 'button' && text(n).trim() === '定位 B2 窗内工序').props.onClick({ currentTarget: {} });
      const afterTree = h.flush(renderWs);
      assert.equal(h.workspaceCalls.length, 2, '异批普通工序在窗内时仅需 2 次读取');
      assert.deepEqual(h.workspaceCalls[1].scope, {
        range_start: '2026-10-21T08:00:00',
        range_end: '2026-10-21T13:00:00',
      });
      assert.equal(walk(afterTree).find(n => n.props && n.props['data-row-ref'] === b2InRowRef).props['aria-selected'], true);
      const snap = h.snapshots.at(-1);
      assert.equal(snap.batch_ref, undefined);
      assert.equal(snap.range_start, '2026-10-21T08:00:00');
      assert.equal(snap.range_end, '2026-10-21T13:00:00');
      assert.equal(snap.query, '车削', '普通跨批定位命中匹配目标时保留搜索词');
      assert.equal(snap.selected_row_ref, b2InRowRef);
      walk(afterTree).find(n => n.type === 'button' && text(n).trim() === '读取范围').props.onClick({ currentTarget: {} });
      const rangeTree = h.flush(renderWs);
      assert.equal(walk(rangeTree).find(n => n.type === 'input' && n.props['aria-label'] === '候选读取开始').props.value, '2026-10-21T08:00:00');
      assert.equal(walk(rangeTree).find(n => n.type === 'input' && n.props['aria-label'] === '候选读取结束').props.value, '2026-10-21T13:00:00');
    }

    // 8h-3: B1 单批 + 08:00-13:00 窗点击异批 B2 窗外资源安排（15:00-17:00）-> 先删 batch_ref 探测再自动 resetScope 扩 {}（3 次读取）
    {
      const h = makeWorkspaceHarness({ workspace: probeWorkspaceRouter, analysis: () => makeProbeAnalysisResp(b2OutOperatorTarget) });
      const RunCandidateWorkspace = h.mod('RunCandidateWorkspace.jsx').default;
      const renderWs = () => h.React.createElement(RunCandidateWorkspace, {
        view: 'gantt',
        initialContext: {
          run_ref: runRef, candidate_ref: candRef, batch_ref: b1BatchRef,
          range_start: '2026-10-21T08:00:00', range_end: '2026-10-21T13:00:00',
          query: 'B-1', candidate_tab: 'delivery',
        },
        onNavigate: () => {}, renderAdoption: () => null, renderTrial: () => null,
        navigation: null, runHistoryReturn: { view: 'analysis', context: {} },
      });
      const beforeTree = h.flush(renderWs);
      walk(beforeTree).find(n => n.type === 'button' && text(n).trim() === '查看 B2 窗外人员安排').props.onClick({ currentTarget: {} });
      const afterTree = h.flush(renderWs);
      assert.equal(h.workspaceCalls.length, 3, '异批目标在窗外时先删 batch_ref 探测再自动扩窗至 {}，共 3 次读取');
      assert.deepEqual(h.workspaceCalls[1].scope, {
        range_start: '2026-10-21T08:00:00',
        range_end: '2026-10-21T13:00:00',
      }, '第 2 次读取必须先保时间窗仅删 batch_ref 探测');
      assert.deepEqual(h.workspaceCalls[2].scope, {}, '探测未命中后第 3 次自动 resetScope 扩回 {}');
      assert.equal(walk(afterTree).find(n => n.props && n.props['data-axis-mode']).props['data-axis-mode'], 'operator');
      assert.equal(walk(afterTree).find(n => n.props && n.props['data-row-ref'] === b2OutRowRef).props['aria-selected'], true, '自动扩窗后成功选中 B2 窗外目标');
      assert.ok(!text(afterTree, true).includes('这道工序位于当前查看范围之外'), '自动扩窗后不应滞留范围外报错');
      const snap = h.snapshots.at(-1);
      assert.equal(snap.batch_ref, undefined);
      assert.equal(snap.range_start, undefined);
      assert.equal(snap.range_end, undefined);
      assert.equal(snap.query, '');
      assert.equal(snap.resource_kind, 'operator');
      assert.equal(snap.resource_ref, operatorRef);
      assert.equal(snap.selected_row_ref, b2OutRowRef);
      walk(afterTree).find(n => n.type === 'button' && text(n).trim() === '读取范围').props.onClick({ currentTarget: {} });
      const rangeTree = h.flush(renderWs);
      assert.equal(walk(rangeTree).find(n => n.type === 'input' && n.props['aria-label'] === '候选读取开始').props.value, '');
      assert.equal(walk(rangeTree).find(n => n.type === 'input' && n.props['aria-label'] === '候选读取结束').props.value, '');
    }

    // 8h-4: B1 单批 + 08:00-13:00 窗点击异批 B2 多段跨窗普通定位（实绩段 12:00-12:30 在窗内使主行落入第 2 次探测响应，
    // 待定位第 2 段计划段 15:00-17:00 selected_segment_index: 1 在窗外；匹配搜索词 '车削'）-> 探测发现第 2 段在窗外后自动第 3 次扩 {} 并选中段 1
    {
      const probeResponses = [];
      const trackingWorkspaceRouter = (cRef, scope) => {
        const resp = probeWorkspaceRouter(cRef, scope);
        probeResponses.push(resp);
        return resp;
      };
      const h = makeWorkspaceHarness({ workspace: trackingWorkspaceRouter, analysis: () => makeProbeAnalysisResp(b2CrossSeg1GenericTarget) });
      const RunCandidateWorkspace = h.mod('RunCandidateWorkspace.jsx').default;
      const renderWs = () => h.React.createElement(RunCandidateWorkspace, {
        view: 'gantt',
        initialContext: {
          run_ref: runRef, candidate_ref: candRef, batch_ref: b1BatchRef,
          range_start: '2026-10-21T08:00:00', range_end: '2026-10-21T13:00:00',
          query: '车削', candidate_tab: 'delivery',
        },
        onNavigate: () => {}, renderAdoption: () => null, renderTrial: () => null,
        navigation: null, runHistoryReturn: { view: 'analysis', context: {} },
      });
      const beforeTree = h.flush(renderWs);
      walk(beforeTree).find(n => n.type === 'button' && text(n).trim() === '定位 B2 窗外第 2 段工序').props.onClick({ currentTarget: {} });
      const afterTree = h.flush(renderWs);
      assert.equal(h.workspaceCalls.length, 3, '跨窗多段目标段在窗外时必须先去批次探测再自动扩窗至 {}，共 3 次读取');
      assert.deepEqual(h.workspaceCalls[1].scope, {
        range_start: '2026-10-21T08:00:00',
        range_end: '2026-10-21T13:00:00',
      }, '第 2 次读取必须先保时间窗仅删 batch_ref 探测');
      assert.ok(probeResponses[1].data.tasks.some(t => t.row_ref === b2CrossRowRef), '第 2 次探测响应因实绩段 12:00-12:30 在窗内而保留主行，防止空跑假绿');
      assert.deepEqual(h.workspaceCalls[2].scope, {}, '第 2 段 15:00-17:00 在窗外时第 3 次自动 resetScope 扩回 {}');
      const selectedRow = walk(afterTree).find(n => n.props && n.props['data-row-ref'] === b2CrossRowRef && n.props['aria-selected'] === true);
      assert.ok(selectedRow, '扩窗后成功选中 B2 跨窗多段目标工序');
      assert.ok(!text(afterTree, true).includes('这道工序位于当前查看范围之外'));
      const snap = h.snapshots.at(-1);
      assert.equal(snap.batch_ref, undefined);
      assert.equal(snap.range_start, undefined);
      assert.equal(snap.range_end, undefined);
      assert.equal(snap.query, '车削', '两步扩窗命中匹配多段目标时仍保留搜索词');
      assert.equal(snap.selected_row_ref, b2CrossRowRef);
      assert.equal(snap.selected_segment_index, 1, '扩窗后精确选中第 2 段（selected_segment_index === 1）');
    }
  }
}

console.log('delay_diagnosis_contract.cjs passed');
