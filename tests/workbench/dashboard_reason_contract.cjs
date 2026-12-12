'use strict';

const path = require('node:path');
const { spawnNodeSync } = require('../_support/spawn_node.cjs');

async function contract(h, assert) {
  const w = h.runtime;
  w.ReactDOM = { createPortal: element => element };
  w.localStorage = h.memoryStorage();
  w.fetch = () => { throw new Error('Unexpected network request'); };

  const DashboardHandling = h.module('DashboardHandling.jsx').DashboardHandling;
  const DashboardHistory = h.module('DashboardHistory.jsx').DashboardHistory;
  const DashboardBasis = h.module('shared/session/write-basis.js');
  const WorkbenchGuards = h.module('WorkbenchGuards.js').default;

  const itemRef = h.reference(41);
  const item = {
    item_ref: itemRef,
    subject: 'B1 · 交期风险',
    category: 'delivery',
    risk: { active: true, code: 'delivery_late', message: '预计晚交 2 小时' },
    handling: {
      status: 'awaiting_verification',
      owner: '张三',
      deadline: '2026-10-20',
      action: '催料复核',
      remark: '采购确认交货，可送检',
      completed_at: null,
      completion_evidence: null,
      evidence_reference_text: null,
      evidence_ref: null,
      history_count: 2,
      deadline_overdue: false,
    },
    transition_rules: {
      reopen: null,
      transitions: {
        new: { backward: true, required_fields: ['remark'] },
        following: { backward: true, required_fields: ['owner', 'deadline', 'action', 'remark'] },
        awaiting_verification: { backward: false, required_fields: ['owner', 'deadline', 'action'] },
        closed: { backward: false, required_fields: ['owner', 'deadline', 'action', 'completed_at', 'completion_evidence', 'evidence_reference_text'] },
      },
    },
    write_context: { write_token: 'w'.repeat(32), capabilities: { transition: true, reopen: true } },
  };

  // 1. DashboardHandling：已有备注的条目开窗，本次原因必须从空起草；退回时拒空；同状态改责任人不带入旧备注；零修改关窗不触发脏守卫。
  const sent = [];
  const ledger = DashboardBasis.createBasisLedger();
  const cmd = {
    busy: false, saved: null, error: null, unconfirmed: false, ledger,
    isUnconfirmed: () => false, frozen: () => null,
    clearRejection() {}, abandon() {}, runRefresh: fn => fn(), replay: async () => {},
    submit: async (_item, action, input) => { sent.push({ action, input }); },
  };
  const read = { data: { item } };
  let closed = 0;
  const prompts = [];
  const unsub = WorkbenchGuards.subscribe(p => { if (p) { prompts.push(p); WorkbenchGuards.resolvePrompt(p.id, false); } });
  try {
    const Host = () => w.React.createElement(DashboardHandling, {
      basis: DashboardBasis.useWriteBasis(ledger, read),
      scope: { category: 'all' },
      command: cmd,
      onClose: () => { closed++; },
      settlement: { loading: false, done: false, error: null, retry() {}, dismiss() { return true; } },
    });
    const m = h.mount(Host, {});
    const findNode = pred => h.walk(m.tree).find(pred);
    const remarkField = () => findNode(n => n.type === 'textarea' && ['原因说明（选填）', '退回原因（必填）'].includes(n.props['aria-label']));
    const statusField = () => findNode(n => n.type === 'select' && n.props['aria-label'] === '目标处置状态');
    const ownerField = () => findNode(n => n.type === 'input' && n.props['aria-label'] === '责任人');
    const button = label => findNode(n => n.type === 'button' && h.text(n).trim() === label);
    const click = node => node.props.onClick({ preventDefault() {}, stopPropagation() {}, currentTarget: {} });

    assert.strictEqual(remarkField().props.value, '', 'New handling action must start with empty remark rather than previous remark');

    // 未修改直接点关闭：不触发离开确认。
    click(button('关闭'));
    await m.settle();
    assert.strictEqual(prompts.length, 0, 'Pristine dialog with empty remark must not trigger dirty guard');
    assert.strictEqual(closed, 1);

    // 切到退回状态：textarea 为空，显示 * 且点提交被拦并标红。
    statusField().props.onChange({ target: { value: 'following' } });
    m.update();
    assert.strictEqual(remarkField().props['aria-label'], '退回原因（必填）');
    assert.strictEqual(remarkField().props['aria-required'], true);
    assert.strictEqual(remarkField().props.value, '');
    click(button('提交处置'));
    await m.settle();
    assert.strictEqual(sent.length, 0, 'Backward transition must not submit when current reason is empty');
    assert.strictEqual(remarkField().props['aria-invalid'], 'true', 'Missing required backward reason marks input aria-invalid');
    assert(h.text(m.tree).includes('退回到更早的处置状态请填写退回原因。'));

    // 切回原状态，只改责任人并留空原因：原因不再必填，提交的 remark 必须是 null，不能带入旧备注。
    statusField().props.onChange({ target: { value: 'awaiting_verification' } });
    ownerField().props.onChange({ target: { value: '李四' } });
    m.update();
    assert.strictEqual(remarkField().props['aria-required'], undefined);
    click(button('提交处置'));
    await m.settle();
    assert.strictEqual(sent.length, 1);
    assert.strictEqual(sent[0].action, 'transition');
    assert.strictEqual(sent[0].input.owner, '李四');
    assert.strictEqual(sent[0].input.remark, null, 'Substantive update without new reason must send remark=null');

    // 切到退回状态并填写本次退回原因：提交成功并带出本次新原因。
    statusField().props.onChange({ target: { value: 'following' } });
    m.update();
    remarkField().props.onChange({ target: { value: '送检不合格退回跟进' } });
    m.update();
    click(button('提交处置'));
    await m.settle();
    assert.strictEqual(sent.length, 2);
    assert.strictEqual(sent[1].input.target_status, 'following');
    assert.strictEqual(sent[1].input.remark, '送检不合格退回跟进');

    m.unmount();

    // 1b. 后端返回多字段 422 错误时，DashboardHandling 经共享 fieldErrors/fieldMessages 标红全部对应输入框并就地提示。
    const serverErr = Object.assign(new Error('关闭必须填写必填项'), {
      code: 'invalid_input',
      fields: [
        { path: 'owner', message: '请填写责任人。' },
        { path: 'completed_at', message: '完成时间不能晚于当前时间。' },
      ],
    });
    const cmdWithErr = { ...cmd, error: serverErr };
    const ErrHost = () => w.React.createElement(DashboardHandling, {
      basis: DashboardBasis.useWriteBasis(ledger, read),
      scope: { category: 'all' },
      command: cmdWithErr,
      onClose() {},
      settlement: { loading: false, done: false, error: null, retry() {}, dismiss() { return true; } },
    });
    const em = h.mount(ErrHost, {});
    const ownerErrInput = h.walk(em.tree).find(n => n.type === 'input' && n.props['aria-label'] === '责任人');
    const completedInput = h.walk(em.tree).find(n => n.type === 'input' && n.props['aria-label'] === '完成时间');
    assert.strictEqual(ownerErrInput.props['aria-invalid'], 'true', 'Backend 422 highlights owner input');
    assert.strictEqual(completedInput.props['aria-invalid'], 'true', 'Backend 422 field error highlights matching input');
    assert(h.text(em.tree).includes('请填写责任人。') && h.text(em.tree).includes('完成时间不能晚于当前时间。'));
    em.unmount();

    // 1c. 处置已确收、值班台按回执读回进行中：窗口锁住关闭（关闭按钮禁用，点了也不关）；读回失败时留窗给「刷新保存结果」，
    // 用户手动关闭才交给宿主 onClose（宿主经 settlement.dismiss 补交这张回执一次）。
    let savedClosed = 0, retried = 0;
    const savedCmd = { ...cmd, saved: { subject: item.subject, receipt: { receipt_ref: 'v'.repeat(32), result: 'committed', data: { handling: item.handling } } } };
    const settling = { loading: true, done: false, error: null, retry() { retried++; }, dismiss() { return false; } };
    const SavedHost = ({ settlement }) => w.React.createElement(DashboardHandling, {
      basis: DashboardBasis.useWriteBasis(ledger, read), scope: { category: 'all' }, command: savedCmd,
      onClose: () => { savedClosed++; }, settlement,
    });
    const sm = h.mount(SavedHost, { settlement: settling });
    const savedButton = label => h.walk(sm.tree).find(n => n.type === 'button' && h.text(n).trim() === label);
    assert(h.text(sm.tree).includes('正在刷新值班台…'), 'Settling receipt shows the refresh status in the dialog');
    assert.strictEqual(savedButton('关闭').props.disabled, true, 'Close is locked while the dashboard re-read for this receipt is running');
    savedButton('关闭').props.onClick({ preventDefault() {}, stopPropagation() {}, currentTarget: {} });
    await sm.settle();
    assert.strictEqual(savedClosed, 0, 'A locked receipt dialog must not reach the host close path');
    const failedRead = Object.assign(new Error('值班台读取超时'), { code: 'timeout' });
    sm.render({ settlement: { ...settling, loading: false, error: failedRead, dismiss() { return true; } } });
    assert(h.text(sm.tree).includes('已保存成功，但值班台还没刷新到最新。'), 'Failed re-read keeps the confirmed receipt with a refresh hint');
    savedButton('刷新保存结果').props.onClick({ preventDefault() {}, stopPropagation() {}, currentTarget: {} });
    assert.strictEqual(retried, 1, 'Refresh saved result only re-reads');
    assert.strictEqual(savedButton('关闭').props.disabled, false);
    savedButton('关闭').props.onClick({ preventDefault() {}, stopPropagation() {}, currentTarget: {} });
    await sm.settle();
    assert.strictEqual(savedClosed, 1, 'Manual close after a failed re-read goes to the host once');
    sm.unmount();
  } finally {
    unsub();
  }

  // 2. DashboardHistory：用真实可达的连续处置序列（关闭 → 重开 → 推进待验证）核对历史原因渲染。
  const initialHandling = {
    status: 'new',
    owner: null,
    deadline: null,
    action: null,
    remark: null,
    completed_at: null,
    completion_evidence: null,
    evidence_reference_text: null,
    evidence_ref: null,
  };
  const closedHandling = {
    status: 'closed',
    owner: '张三',
    deadline: '2026-10-20',
    action: '催料复核',
    remark: '关闭处置',
    completed_at: '2026-10-12T08:00:00',
    completion_evidence: '已确认到料入库',
    evidence_reference_text: '入库单 RK-1012',
    evidence_ref: null,
  };
  const reopenedHandling = {
    status: 'following',
    owner: '张三',
    deadline: '2026-10-20',
    action: '催料复核',
    remark: '复查发现异常',
    completed_at: null,
    completion_evidence: null,
    evidence_reference_text: null,
    evidence_ref: null,
  };
  const awaitingHandling = {
    status: 'awaiting_verification',
    owner: '张三',
    deadline: '2026-10-20',
    action: '催料复核',
    remark: '推进处置为待验证',
    completed_at: null,
    completion_evidence: null,
    evidence_reference_text: null,
    evidence_ref: null,
  };
  const historyItem = {
    ...item,
    handling: { ...awaitingHandling, history_count: 3, deadline_overdue: false },
  };
  const historyItems = [
    {
      history_ref: h.reference(51),
      sequence: 3,
      action: 'transition',
      before: reopenedHandling,
      after: awaitingHandling,
      reason: '推进处置为待验证',
      local_operator: '班长',
      recorded_at: '2026-10-12T10:00:00',
      receipt_ref: 'r'.repeat(32),
      source_snapshot: {
        as_of: '2026-10-12T10:00:00',
        snapshot_ref: 's'.repeat(32),
        source: { risk: item.risk, source: { kind: 'delivery', batch_id: 'B1' } },
      },
    },
    {
      history_ref: h.reference(52),
      sequence: 2,
      action: 'reopen',
      before: closedHandling,
      after: reopenedHandling,
      reason: '复查发现异常',
      local_operator: '班长',
      recorded_at: '2026-10-12T09:00:00',
      receipt_ref: 'q'.repeat(32),
      source_snapshot: {
        as_of: '2026-10-12T09:00:00',
        snapshot_ref: 't'.repeat(32),
        source: { risk: item.risk, source: { kind: 'delivery', batch_id: 'B1' } },
      },
    },
    {
      history_ref: h.reference(53),
      sequence: 1,
      action: 'transition',
      before: initialHandling,
      after: closedHandling,
      reason: '关闭处置',
      local_operator: '班长',
      recorded_at: '2026-10-12T08:00:00',
      receipt_ref: 'p'.repeat(32),
      source_snapshot: {
        as_of: '2026-10-12T08:00:00',
        snapshot_ref: 'u'.repeat(32),
        source: { risk: item.risk, source: { kind: 'delivery', batch_id: 'B1' } },
      },
    },
  ];
  const historyRead = { data: { item: historyItem, history: { items: historyItems, page: { number: 1, pages: 1, total: 3, size: 20 } } } };
  const histTree = h.render(DashboardHistory, {
    read: { result: historyRead, shown: historyRead, loading: false, error: null },
    item: historyItem,
    selected: itemRef,
    onPage() {},
    onSelect() {},
    rows: [historyItem],
    onHandle() {},
    busy: false,
  });
  const articles = h.walk(histTree).filter(n => n.type === 'article');
  assert.strictEqual(articles.length, 3);
  const headings = articles.map(article => h.text(h.walk(article).find(n => n.type === 'b')));
  const reasonLines = articles.map(article => h.text(h.walk(article).find(n => n.type === 'p')));
  assert.deepStrictEqual(headings, [
    '第 3 次 · 跟进中 → 待验证',
    '第 2 次 · 已关闭 → 跟进中 · 重新打开',
    '第 1 次 · 待分析 → 已关闭',
  ]);
  assert.deepStrictEqual(reasonLines, [
    '原因说明：推进处置为待验证',
    '重开原因：复查发现异常',
    '原因说明：关闭处置',
  ]);

  // 3. 值班台整页（真实 DashboardContract、传输层与 useQuery，只替换网络应答）：父列表换新票、条目详情 / 处置历史按新票重读期间，
  // 屏上靠同一条目的 shown 接着显示上一次读回的详情与历史，不闪成加载占位；同时这一节的动作全部锁住——
  // 列表重读时行选择、清单翻页与改页容量、详情钻取（处置 / 看历史 / 跳转）、历史下拉与历史翻页禁用；
  // 列表读回、子查询还在重读时只放开列表这一节（行选择与清单翻页），详情钻取与历史处置 / 翻页等子查询读回再放开。
  const WorkbenchDashboardWorkspace = h.module('DashboardWorkspace.jsx').WorkbenchDashboardWorkspace;
  const summary = extra => ({ state: 'loaded', risk_count: 1, known_risk_count: 1, closed_count: 0, issues: [], evaluation_gaps: [], ...extra });
  const liveItem = {
    ...item,
    source: { kind: 'delivery', batch_id: 'B1' },
    source_state: 'current',
    navigation: [{ view: 'gantt', context: {}, enabled: true }],
  };
  const listData = () => ({
    as_of: '2026-10-26T08:00:00', plan: null,
    categories: { delivery: summary(), actual: summary(), external: summary(), downtime: summary(), material: summary() },
    items: [liveItem], page: { number: 1, size: 20, total: 21, pages: 2, has_more: true },
    checked_item: null, checked_batch: null, analysis: null, analysis_error: null,
    candidate_catalog: { state: 'loaded', runs: [], issues: [] },
  });
  const historyData = () => ({ item: liveItem, history: { items: historyItems, page: { number: 1, pages: 2, total: 21, size: 20 } } });
  const gates = { list: null, detail: null, history: null }, calls = { list: [], detail: [], history: [] };
  let ticket = 'a'.repeat(32);
  const answer = (lane, build) => call => {
    calls[lane].push(call);
    const reply = () => h.route.envelope(build(), { snapshot_ref: ticket });
    return gates[lane] ? gates[lane].promise.then(reply) : reply();
  };
  h.serve({
    'GET /api/workbench/v1/dashboard': answer('list', listData),
    'GET /api/workbench/v1/dashboard/items/*': answer('detail', () => ({ item: liveItem })),
    'GET /api/workbench/v1/dashboard/items/*/history': answer('history', historyData),
  });
  const page = h.mount(WorkbenchDashboardWorkspace, { initialContext: { scope: { category: 'delivery' }, tab: 'items', item_ref: itemRef }, onNavigate() {} });
  const release = lane => { const gate = gates[lane]; gates[lane] = null; gate.resolve(); };
  try {
    await page.settle();
    const node = pred => h.walk(page.tree).find(pred);
    const labelled = (type, label) => node(n => n.type === type && n.props['aria-label'] === label);
    const named = label => node(n => n.type === 'button' && h.text(n).trim() === label);
    const detailSection = () => labelled('section', '条目详情');
    const detailRef = () => detailSection() ? detailSection().props['data-detail-ref'] : null;
    const rowButton = () => labelled('button', '查看 ' + liveItem.subject + ' ' + '交期风险');
    const drills = () => ['登记处置', '查看处置历史', '计划甘特'].map(label => named(label).props.disabled);
    const listLocks = () => [rowButton().props.disabled, labelled('button', '清单下一页').props.disabled, labelled('select', '每页条目数').props.disabled];
    // 首读落定：详情可钻取，行选择与翻页可用。
    assert.strictEqual(calls.list.length, 1);
    assert.strictEqual(calls.detail.length, 1);
    assert.strictEqual(detailRef(), itemRef);
    assert.strictEqual(detailSection().props['aria-busy'], false);
    assert.deepStrictEqual(drills(), [false, false, false]);
    assert.deepStrictEqual(listLocks(), [false, false, false]);

    // 父列表换新票：重读进行中屏上接着是同一份清单与详情（详情不因列表重读而重读），行选择、翻页、改页容量与详情钻取全部锁住。
    gates.list = h.route.deferred(); ticket = 'b'.repeat(32);
    labelled('button', '刷新值班台').props.onClick({ preventDefault() {}, stopPropagation() {}, currentTarget: {} });
    await page.settle();
    assert.strictEqual(calls.list.length, 2, 'Refresh issues one new list read');
    assert.strictEqual(calls.detail.length, 1, 'Item detail is not re-read while the list ticket is still the shown one');
    assert.strictEqual(detailRef(), itemRef, 'Shown item detail stays while the list re-reads');
    assert.strictEqual(detailSection().props['aria-busy'], true);
    assert.deepStrictEqual(drills(), [true, true, true], 'Item drill-downs are locked while the list re-reads');
    assert.deepStrictEqual(listLocks(), [true, true, true], 'Row selection, paging and page size are locked while the list re-reads');

    // 新票读回：详情按新票重读（同一条目），重读期间详情照常显示上一次读回的内容、不出现加载占位，钻取仍锁；列表这一节已放开。
    gates.detail = h.route.deferred();
    release('list');
    await page.settle();
    assert.strictEqual(calls.detail.length, 2, 'New list ticket re-reads the same item detail');
    assert.strictEqual(calls.detail[1].query.snapshot_ref, 'b'.repeat(32));
    assert.strictEqual(detailRef(), itemRef, 'Same-item detail re-read keeps the shown detail on screen');
    assert(!h.text(page.tree).includes('正在读取这条记录的详情'), 'Same-item detail re-read must not flash the loading placeholder');
    assert.strictEqual(detailSection().props['aria-busy'], true);
    assert.deepStrictEqual(drills(), [true, true, true], 'Drill-downs wait for the detail read of the new ticket');
    assert.deepStrictEqual(listLocks(), [false, false, false], 'The settled list section is usable again');
    release('detail');
    await page.settle();
    assert.strictEqual(detailSection().props['aria-busy'], false);
    assert.deepStrictEqual(drills(), [false, false, false]);

    // 处置历史：同样父换新票、历史按新票重读，屏上接着是这条条目上一次读回的历史；处置、历史翻页与历史下拉按各自那一节锁住。
    named('处置历史').props.onClick({ preventDefault() {}, stopPropagation() {}, currentTarget: {} });
    await page.settle();
    const historySection = () => labelled('section', '处置历史');
    const historyShown = () => h.walk(historySection()).filter(n => n.type === 'article').length;
    const historyLocks = () => [named('登记处置').props.disabled, labelled('button', '历史下一页').props.disabled, labelled('select', '选择历史条目').props.disabled];
    assert.strictEqual(calls.history.length, 1);
    assert.strictEqual(historyShown(), 3);
    assert.deepStrictEqual(historyLocks(), [false, false, false]);
    gates.list = h.route.deferred(); ticket = 'c'.repeat(32);
    labelled('button', '刷新值班台').props.onClick({ preventDefault() {}, stopPropagation() {}, currentTarget: {} });
    await page.settle();
    assert.strictEqual(calls.history.length, 1, 'History is not re-read while the list ticket is still the shown one');
    assert.strictEqual(historyShown(), 3);
    assert.deepStrictEqual(historyLocks(), [true, true, true], 'History handling, paging and item picker are locked while the list re-reads');
    gates.history = h.route.deferred();
    release('list');
    await page.settle();
    assert.strictEqual(calls.history.length, 2, 'New list ticket re-reads the same item history');
    assert.strictEqual(calls.history[1].query.snapshot_ref, 'c'.repeat(32));
    assert.strictEqual(historyShown(), 3, 'Same-item history re-read keeps the shown history on screen');
    assert(!h.text(page.tree).includes('正在读取这条记录的处置历史'), 'Same-item history re-read must not flash the loading placeholder');
    assert.strictEqual(historySection().props['aria-busy'], true);
    assert.deepStrictEqual(historyLocks(), [true, true, false], 'History handling and paging wait for the history read; the settled list picker is usable');
    release('history');
    await page.settle();
    assert.strictEqual(historySection().props['aria-busy'], false);
    assert.deepStrictEqual(historyLocks(), [false, false, false]);
  } finally {
    // 断言失败时也放掉还挂着的读取并卸载页面，进程按失败及时退出，不等读取超时。
    Object.keys(gates).forEach(lane => { if (gates[lane]) release(lane); });
    page.unmount();
  }

  return { dashboard_reason_contract: 'OK' };
}

const repoRoot = path.join(__dirname, '../..');
const result = spawnNodeSync([path.join(__dirname, '../_support/gantt_current_runtime.cjs')], {
  cwd: repoRoot,
  timeout: 30000,
  input: JSON.stringify({ root: repoRoot, program: `return (${contract.toString()})(h, assert);` }),
}, 'Dashboard reason contract');
console.log(result.stdout);
