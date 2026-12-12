"""现场报工表单：缺授权二选一换新操作编号重新提交，结果未知才原样重放；经办人记忆开窗读一次、确收后写一次。

经办人记忆用真实 ``WorkbenchHandlerMemory``，只把沙箱的本机存储换成记录读写的桩。
"""

from tests.workbench.test_workbench_editor_lifecycle_contract import _SANDBOX_PREAMBLE, _run_node


def test_cover_choice_is_a_new_submit_and_the_handler_is_remembered_once_after_confirmation():
    report = _run_node(
        _SANDBOX_PREAMBLE
        + r"""
        // 真实 FieldWorkspace + FieldDetail + FieldEditor + useCommand + 经办人记忆，只换网络层与本机存储。
        const planRef = ref(1601), taskRef = ref(1602), opRef = ref(1603);
        let keySeq = 0;
        const executes = [], outcomes = [], writes = [];
        const mkTask = () => ({
          task_ref: taskRef, plan_ref: planRef, operation_ref: opRef, batch_id: 'B-1601', sequence: 10, operation_label: '车削',
          piece_id: null, quantity: 10, batch_quantity: 10, quantity_reason: null, source: 'internal',
          planned_start: '2026-10-12T08:00:00', planned_end: '2026-10-12T12:00:00',
          execution: {
            execution_state: 'in_progress', closed_out_maintenance: false, known_completed_quantity: 2, remaining_quantity: 8,
            target_quantity: 10, unknown_record_count: 0, data_gaps: [], voided_reports: [], reports: [],
            write_context: { write_token: tok('1'), capabilities: { create: true }, blocked_reasons: [] },
          },
        });
        const notAuthorized = () => Object.assign(new Error('人员“O1”的技能能做这道工序，但还没有设备“M1”的操作授权。'), {
          status: 409, code: 'operator_machine_not_authorized', confirmedUncommitted: true,
          fields: [{ path: 'actual_operator_ref', message: '缺授权' }, { path: 'actual_machine_ref', message: '缺授权' }] });
        const sb = createSandbox({});
        const R = sb.ctx.React;
        sb.ctx.localStorage = { getItem: () => '老王', setItem: (key, value) => { writes.push(value); } };
        Object.getPrototypeOf(sb.document.body).getBoundingClientRect = () => ({ top: 0, left: 0, bottom: 10, right: 10, width: 10, height: 10 });
        sb.ctx.innerHeight = 800;
        sb.ctx.__wbStubs = {
          'shared/network/transport.js': { requestKey: p => p + '-' + (++keySeq).toString(16).padStart(48, '0'), types: {} },
          'resource-api.js': {
            forNamespace: () => ({
              preview: async (path, body) => {
                if (path === 'execution/tasks') {
                  return {
                    meta: { snapshot_ref: tok('s') }, warnings: [],
                    data: {
                      plan: { plan_ref: planRef, display_name: '正式计划', is_current_official: true, version: 1 },
                      scope: { plan_ref: planRef, state: 'all' }, summary: {}, closed_out_batches: [],
                      page: { number: 1, size: 20, total: 1, pages: 1 }, tasks: [mkTask()],
                      ...(body.check_task_ref ? { checked_task: { task_ref: body.check_task_ref, in_scope: true } } : {}),
                    },
                  };
                }
                if (path === 'execution/tasks/' + taskRef) return { meta: { snapshot_ref: tok('d') }, warnings: [], data: { task: mkTask() } };
                throw new Error('unexpected preview ' + path);
              },
              execute: async (path, body) => {
                executes.push({ request_key: body.request_key, write_token: body.write_token, input: body.input });
                const next = outcomes.shift();
                if (next) throw next;
                // 同后端回执：申请永久加入授权的保存回执带上这次加入的人机授权，其余为空。
                const added = body.input.grant_machine_permission ? [{ operator_id: 'O1', machine_id: 'M1' }] : [];
                return { ok: true, result: 'committed', receipt_ref: tok('r'), data: { machine_permissions_added: added } };
              },
            }),
          },
          'ResourceControls.jsx': controlsStub(R),
          'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
          'WorkbenchControls.jsx': { usePrintLayout: () => false },
          'GanttPresentation.js': {}, 'PointContract.js': {}, 'PointGanttModel.js': {}, 'GanttPresentationUI.jsx': {}, 'PointGantt.jsx': {},
          'FieldVoidEditor.jsx': () => null,
          'FieldFilters.jsx': () => null,
          'FieldFiles.jsx': () => null,
          'FieldTable.jsx': ({ tasks, onOpen }) => R.createElement('div', null, tasks.map(t => R.createElement('button', { key: t.task_ref, onClick: () => onOpen(t.task_ref) }, '打开 ' + t.batch_id))),
          'WorkbenchPageContext.jsx': { useSnapshot() {} },
          'WorkbenchCaption.jsx': { useCaption() {} },
          'WorkbenchFormat.js': { dateTime: String, number: String, integerText: String, hours: String },
          'WorkbenchTerms.js': {
            execution_states: { in_progress: '进行中', complete: '已完工' }, report_actions: {}, current_official: '当前正式计划', historical_official: '历史计划',
            plan_version: v => 'v' + v, outcomes: { done: x => x + '已完成' },
          },
        };
        const getMod = sb.load([
          'shared/contract/kit.js', 'WorkbenchGuards.js', 'WorkbenchHandlerMemory.js', 'resource-contract.js', 'shared/session/command-session.js',
          'shared/session/query.js', 'shared/session/subject-lifecycle.js', 'FieldContract.js', 'FieldDraftModel.js', 'FieldAPI.js', 'FieldControls.jsx',
          'FieldEditorFields.jsx', 'FieldEditor.jsx', 'FieldDetail.jsx', 'FieldWorkspace.jsx',
        ]);
        const Guards = getMod('WorkbenchGuards.js').default;
        const unsubscribe = Guards.subscribe(p => { if (p) Guards.resolvePrompt(p.id, true); });
        const { FieldWorkspace } = getMod('FieldWorkspace.jsx');
        const m = sb.mount(R.createElement(FieldWorkspace, { initialContext: {}, onNavigate() {} }));
        await sb.turns(4);
        sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '打开 B-1601'));
        await sb.turns(4);
        const form = () => sb.document.find(n => n.tagName === 'FORM' && n.attributes['aria-label'] === '本次报工') || null;
        const button = text => sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === text) || null;
        const choiceDialog = () => sb.document.find(n => n.attributes && n.attributes['data-modal'] === '这个人还没有这台设备的授权') || null;
        const createButton = () => button('新增本次报工');
        const openEditor = async () => {
          sb.click(createButton());
          await sb.turns(2);
          form().reportValidity = () => true;
          sb.change(form().find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '本次完成数量'), '1');
        };
        const waitClosed = async () => { for (let i = 0; i < 200 && (form() || !createButton()); i++) await new Promise(resolve => setTimeout(resolve, 1)); };

        // 一、开窗只读一次记忆预填经办人；提交被判缺授权：弹二选一，还没写记忆。
        await openEditor();
        assert.equal(form().find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '经办人').value, '老王', '经办人按本机记忆预填');
        outcomes.push(notAuthorized());
        sb.submitForm(form());
        await sb.turns(4);
        assert(choiceDialog(), '缺授权且技能对得上：弹出二选一');
        sameJson(writes, [], '没确收前不写记忆');
        // 「返回修改」只收起弹窗，不发命令；再次保存是新提交，又被判缺授权。
        sb.click(button('返回修改'));
        await sb.turns(2);
        assert(!choiceDialog(), '返回修改收起弹窗');
        assert.equal(executes.length, 1);
        outcomes.push(notAuthorized());
        sb.submitForm(form());
        await sb.turns(4);
        assert(choiceDialog(), '再次被判缺授权，重新弹出二选一');
        // 选「仅本次临时顶班」：改了载荷的新提交，换新操作编号；写票仍是这份详情的票。
        outcomes.push(Object.assign(new Error('保存超时'), { code: 'timeout', confirmedUncommitted: false }));
        sb.click(button('仅本次临时顶班'));
        await sb.turns(4);
        assert.equal(executes.length, 3);
        assert.equal(executes[1].input.temporary_cover, undefined, '没选之前不带顶班');
        assert.equal(executes[2].input.temporary_cover, true, '选了顶班才带顶班');
        assert.equal('grant_machine_permission' in executes[2].input, false, '顶班不带申请授权');
        assert.equal(new Set(executes.map(row => row.request_key)).size, 3, '每次确认未提交之后的新提交都换新操作编号');
        sameJson(executes.map(row => row.write_token), [tok('1'), tok('1'), tok('1')], '同一份详情的写票');
        assert(!choiceDialog(), '结果未知不弹二选一');
        // 结果未知：保存按原编号、原载荷重放，成功后关窗并只写一次记忆。
        sb.submitForm(form());
        await sb.turns(4);
        assert.equal(executes.length, 4);
        sameJson([executes[3].request_key, executes[3].input], [executes[2].request_key, executes[2].input], '结果未知按原编号原载荷重放');
        await waitClosed();
        assert(!form(), '确收后关窗');
        sameJson(writes, ['老王'], '服务端确收后用送出的经办人写一次记忆');
        const grantNotice = () => sb.document.find(n => n.tagName === 'P' && n.textContent.startsWith('这次保存同时永久加入了设备授权')) || null;
        assert(!grantNotice(), '临时顶班不加授权，不出授权提示');

        // 二、选「永久加入授权并提交」：同样是新提交，只带申请授权。
        executes.length = 0;
        await openEditor();
        outcomes.push(notAuthorized());
        sb.submitForm(form());
        await sb.turns(4);
        sb.click(button('永久加入授权并提交'));
        await sb.turns(4);
        assert.equal(executes.length, 2);
        assert.equal(executes[1].input.grant_machine_permission, true);
        assert.equal('temporary_cover' in executes[1].input, false, '申请授权不带顶班');
        assert.notEqual(executes[1].request_key, executes[0].request_key, '选完换新操作编号');
        await waitClosed();
        sameJson(writes, ['老王', '老王'], '每次确收各写一次');
        assert.equal(grantNotice() && grantNotice().textContent, '这次保存同时永久加入了设备授权：O1 可操作 M1。', '保存提示下方说明这次永久加入的授权');
        m.unmount();
        unsubscribe();
        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True


def test_void_editor_prefills_the_handler_once_and_compares_the_draft_with_that_initial_value():
    report = _run_node(
        _SANDBOX_PREAMBLE
        + r"""
        const sb = createSandbox({});
        const R = sb.ctx.React;
        const reportRef = ref(1701), rev1 = tok('1');
        const voidQueue = [], commandQueue = [], commands = [], writes = [], drafts = [];
        let keySeq = 0, memory = '老王';
        sb.ctx.localStorage = { getItem: () => memory, setItem: (key, value) => { writes.push(value); } };
        const take = queue => { const next = queue.shift(); if (next instanceof Error) throw next; return next; };
        sb.ctx.__wbStubs = {
          'shared/network/transport.js': { requestKey: p => p + '-' + (++keySeq).toString(16).padStart(48, '0'), saveBlob() {}, types: {} },
          'FieldAPI.js': {
            previewVoid: async () => take(voidQueue),
            command: async (kind, action, target, body) => { commands.push({ action, input: body.input }); return take(commandQueue); },
          },
          'ResourceControls.jsx': controlsStub(R),
          'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
          'WorkbenchFormat.js': { dateTime: String, number: String, integerText: String, hours: String },
          'WorkbenchTerms.js': { execution_states: { in_progress: '进行中' }, report_actions: {}, outcomes: { done: x => x + '已完成' } },
        };
        const getMod = sb.load([
          'shared/contract/kit.js', 'resource-contract.js', 'WorkbenchGuards.js', 'WorkbenchHandlerMemory.js', 'shared/session/command-session.js',
          'shared/session/query.js', 'shared/session/preview-session.js', 'FieldContract.js', 'FieldControls.jsx', 'FieldVoidEditor.jsx',
        ]);
        const { useCommand } = getMod('shared/session/command-session.js');
        const { FieldVoidEditor } = getMod('FieldVoidEditor.jsx');
        const api = sb.ctx.__wbStubs['FieldAPI.js'];
        const record = { report_ref: reportRef, revision_ref: rev1, report_no: 'R-1701', completed_quantity: 5, effective_processing_hours: 2 };
        function VoidHost() {
          const command = useCommand(api);
          return R.createElement(FieldVoidEditor, { record, command, retained: null, guardOwner: 'void-guard',
            onDraft: value => drafts.push(value), onRefresh() {}, onClose() {} });
        }
        const m = sb.mount(R.createElement(VoidHost));
        const form = () => sb.document.find(n => n.tagName === 'FORM' && n.attributes['aria-label'] === '撤销这次报工');
        const handler = () => sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '经办人');
        const button = text => sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === text) || null;
        form().reportValidity = () => true;
        await sb.turns();
        assert.equal(handler().value, '老王', '经办人按本机记忆预填');
        assert.equal(drafts.at(-1).dirty, false, '预填不算未保存的改动');
        sameJson(drafts.at(-1).initialDraft, { reason: '', declared_operator: '老王' }, '草稿与脏判断基线共用一次初值');
        // 另一个标签页之后改了记忆，这份草稿既不跟着变也不变脏。
        memory = '小李';
        sb.change(handler(), '老王');
        await sb.turns();
        assert.equal(drafts.at(-1).dirty, false, '改回初值仍不算改动');
        sb.change(sb.document.find(n => n.tagName === 'TEXTAREA' && n.attributes['aria-label'] === '撤销原因'), '录错数量');
        await sb.turns();
        assert.equal(drafts.at(-1).dirty, true, '填了撤销原因才算有改动');
        voidQueue.push({ data: { can_confirm: true, state: 'active', downstream_impacts: [], warnings: [],
          before: { known_completed_quantity: 5 }, after: { known_completed_quantity: 0, remaining_quantity: 10, execution_state: 'in_progress' },
          target_report: { report_ref: reportRef, original_revision_ref: rev1 }, write_context: { write_token: tok('v') } } });
        sb.submitForm(form());
        await sb.turns();
        commandQueue.push({ ok: true, result: 'committed', receipt_ref: tok('r'), data: {} });
        sb.click(button('确认撤销这次报工'));
        await sb.turns(4);
        sameJson(commands.map(c => c.input.declared_operator), ['老王'], '撤销带预填的经办人');
        // 编辑器确收后立刻由现场页关闭：记忆由现场页按这次冻结提交写一次（见上一个用例），编辑器自己不写。
        sameJson(writes, [], '撤销编辑器自己不写记忆');
        m.unmount();
        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True
