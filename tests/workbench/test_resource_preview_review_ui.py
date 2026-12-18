"""资源、关系、日历、物料文件共用的逐行预检，以及班次档逐日规则的真实组件渲染契约（React 18 VM）。"""

from tests.workbench.test_workbench_editor_lifecycle_contract import _SANDBOX_PREAMBLE, _run_node


def test_shared_file_preview_shows_the_rows_final_outcome_and_only_asks_review_when_the_batch_can_be_submitted():
    report = _run_node(
        _SANDBOX_PREAMBLE
        + r"""
        // 真实的文件操作流程、逐行预检与各资源合同，只替换网络应答和无关外观。
        let keySeq = 0, payload = null;
        const expiresAt = new Date(Date.now() + 600000).toISOString();
        const fileApi = {
          list: async () => sb.arrive({ meta: { snapshot_ref: tok('l') }, warnings: [], data: { entities: [], page: { number: 1, size: 20, total: 0, pages: 1 } } }),
          preview: async () => sb.arrive({ meta: { snapshot_ref: null }, warnings: [], data: { preview_ref: tok('p'), expires_at: expiresAt,
            write_context: { write_token: tok('p'), capabilities: {}, blocked_reasons: [] }, ...payload } }),
          command: async () => { throw new Error('预检阶段不应提交'); },
        };
        const sb = createSandbox({});
        const R = sb.ctx.React;
        sb.ctx.FormData = class { constructor() { this.fields = new Map(); } append(key, value) { this.fields.set(key, value); } get(key) { return this.fields.get(key); } };
        sb.ctx.__wbStubs = {
          'shared/network/transport.js': { requestKey: p => p + '-' + (++keySeq).toString(16).padStart(48, '0'), types: { csv: 'text/csv', xlsx: 'application/xlsx' } },
          'resource-api.js': { forNamespace: () => fileApi },
          'ResourceControls.jsx': controlsStub(R),
          'ResourceForms.jsx': { Feedback: () => null },
          'WorkbenchGuards.js': { useDirtyGuard: () => 'preview-review', confirmLeave: async () => true },
          'WorkbenchFormat.js': { number: String, dateTime: String },
          'WorkbenchTerms.js': { download_started: String, skill_levels: { normal: '普通', expert: '熟练' }, primary_machine: { yes: '是', no: '否' } },
          'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
        };
        const getMod = sb.load(['shared/contract/kit.js', 'resource-contract.js', 'shared/session/write-basis.js', 'shared/session/command-session.js', 'shared/session/query.js',
          'shared/session/preview-session.js', 'shared/ui/file-input.js', 'shared/session/useImportFlow.js', 'shared/ui/ImportDialogShell.jsx',
          'ResourceMaterialContract.js', 'ResourceFileContract.js',
          'RelationFileContract.js', 'CalendarFileContract.js', 'ResourceMaterialPreview.jsx', 'ResourceMaterialActions.jsx']);
        const { ResourceMaterialActions, ResourceFileActionFlow } = getMod('ResourceMaterialActions.jsx');
        const ResourceFile = getMod('ResourceFileContract.js').default, RelationFile = getMod('RelationFileContract.js').default;
        const CalendarFile = getMod('CalendarFileContract.js').default;
        // 宿主（ResourceLive）的写后读结算与逐行预检正交（本用例不提交）：直挂组件时交空闲态。
        const idleSettlement = { loading: false, done: false, error: null, retry() {}, dismiss: () => true };
        const btn = text => sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === text);
        const ack = () => sb.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'checkbox');
        const filterOptions = () => sb.document.find(n => n.tagName === 'SELECT' && n.attributes['aria-label'] === '预检明细筛选').childNodes.map(n => n.textContent);
        const headers = () => sb.document.findAll(n => n.tagName === 'TH').map(n => n.textContent);
        const row = number => sb.document.find(n => n.tagName === 'TR' && n.attributes['data-resource-row'] === String(number));
        const cells = number => row(number).childNodes.map(n => n.textContent);
        const xlsx = { name: '资料.xlsx', size: 16, slice: () => ({ arrayBuffer: async () => new Uint8Array([80, 75, 3, 4]).buffer }) };
        const pick = () => {
          const input = sb.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'file');
          sb.ctx.ReactDOM.flushSync(() => sb.handlers(input).onChange({ target: { files: [xlsx], value: xlsx.name }, currentTarget: input }));
        };
        const base = { entity_ref: null, before: null, after: null, changes: {}, errors: [], notes: [], requires_confirmation: false, reference_count: 0, reference_fields: [] };
        const summary = counts => ({ new: 0, update: 0, unchanged: 0, delete: 0, rejected: 0, ...counts });
        const open = async (element, data) => {
          payload = data;
          const host = sb.mount(element);
          if (element.props.mode === 'import') pick();
          sb.click(btn('开始预检'));
          await sb.turns(4);
          return host;
        };
        const request = { snapshot_ref: tok('s'), scope: { size: 20 }, refs: [ref(1), ref(2)] };
        const flow = (mode, contract) => R.createElement(ResourceFileActionFlow, { mode, request, contract, settlement: idleSettlement, onClose() {}, onCommitted() {} });

        // ① 供应商文件：停用 SUP-A 这一行要写、需额外核对；SUP-X 这一行被拒。整批不能提交，不引导勾选，按钮只说要先修正。
        {
          const supplier = { business_code: '供应商编号', label: '名称', status: '状态' };
          const host = await open(flow('import', ResourceFile.create('supplier')), {
            operation: 'supplier.import', can_confirm: false, summary: summary({ update: 1, rejected: 1 }),
            columns: Object.entries(supplier).map(([key, label]) => ({ key, label })),
            rows: [
              { ...base, row: 2, business_code: 'SUP-A', action: 'update', result: 'update', requires_confirmation: true,
                before: { business_code: 'SUP-A', label: 'A 厂', status: 'active' }, after: { business_code: 'SUP-A', label: 'A 厂', status: 'inactive' },
                changes: { status: { before: 'active', after: 'inactive' } } },
              { ...base, row: 3, business_code: 'SUP-X', action: 'create', result: 'rejected',
                errors: [{ row: 3, field: 'business_code', code: 'invalid_input', message: '编号不能有首尾空格。' }] },
            ],
          });
          sameJson(filterOptions(), ['全部 2 行', '拒绝行 1', '需额外核对的行 1'], '①: 筛选项按实际意思叫“需额外核对的行”');
          assert(!ack(), '①: 整批不能提交时不出现核对勾选');
          assert.equal(btn('确认导入').attributes['data-reason'], '存在未通过检查的行，请修正后重新预检。', '①: 按钮只提示先修正被拒的行');
          assert(cells(3)[3].includes('要新增，未通过检查，不会写入'), '①: 被拒的新增行“修改后”说明请求的动作');
          host.unmount();
        }

        // ② 关系文件：删除一条并不存在的关系被拒。“修改后”只说请求了删除、没有通过，不写“删除后不再存在”；被拒的行不要求核对。
        {
          const host = await open(flow('import', RelationFile.create('operator_machine')), {
            operation: 'operator_machine.import', can_confirm: false, summary: summary({ unchanged: 1, rejected: 1 }),
            columns: [{ key: 'operator_code', label: '工号' }, { key: 'machine_code', label: '设备编号' }, { key: 'action', label: '操作' }],
            rows: [
              { ...base, row: 2, business_code: 'O1 / M1', action: 'upsert', result: 'unchanged', reference_count: 1,
                before: { operator_code: 'O1', machine_code: 'M1' }, after: { operator_code: 'O1', machine_code: 'M1' } },
              { ...base, row: 3, business_code: 'O1 / M2', action: 'delete', result: 'rejected', reference_count: 1,
                errors: [{ row: 3, field: 'action', code: 'invalid_input', message: '系统里没有这条关系，不能删除。请核对工号和设备编号。' }] },
            ],
          });
          const refused = cells(3);
          assert(!refused[3].includes('删除后不再存在'), '②: 被拒的删除行不写“删除后不再存在”');
          assert(refused[3].includes('要删除，未通过检查，不会写入'), '②: 被拒的删除行说明请求的动作');
          assert.equal(refused[4], '1 项', '②: 关系文件照常显示这个人的授权数');
          assert(sb.document.body.textContent.includes('第 3 行 · 操作：系统里没有这条关系，不能删除。'), '②: 拒绝原因列在这一行下方');
          sameJson(filterOptions(), ['全部 2 行', '拒绝行 1', '需额外核对的行 0']);
          assert(!ack(), '②: 整批不能提交时不出现核对勾选');
          host.unmount();
        }

        // ③ 供应商批量删除：删掉全厂仅有的两家可用供应商被拒。“修改后”不写“删除后不再存在”，整批不能删时不引导勾选删除明细。
        {
          const host = await open(flow('bulk', ResourceFile.create('supplier')), {
            operation: 'supplier.bulk_delete', can_confirm: false, summary: summary({ rejected: 2 }), columns: [{ key: 'business_code', label: '供应商编号' }],
            rows: [1, 2].map(number => ({ ...base, row: number, business_code: 'SUP-' + number, entity_ref: ref(number), action: 'delete', result: 'rejected',
              before: { business_code: 'SUP-' + number }, errors: [{ row: number, field: 'entity_ref', code: 'constraint_conflict',
                message: '全厂至少要保留一家可用供应商，不能停用或删除最后一家可用供应商。' }] })),
          });
          for (const number of [1, 2]) {
            assert(!cells(number)[3].includes('删除后不再存在'), '③: 被拒的批量删除行不写“删除后不再存在”');
            assert(cells(number)[3].includes('要删除，未通过检查，不会写入'), '③: 被拒的批量删除行说明请求的动作');
          }
          assert(!ack(), '③: 整批不能删除时不出现删除核对勾选');
          assert.equal(btn('确认删除').attributes['data-reason'], '存在未通过检查的行，请修正后重新预检。');
          host.unmount();
        }

        // ④ 能删的批量删除照旧：真正删掉的行写“删除后不再存在”，要勾选核对删除明细后才能确认。
        {
          const host = await open(flow('bulk', ResourceFile.create('supplier')), {
            operation: 'supplier.bulk_delete', can_confirm: true, summary: summary({ delete: 1 }), columns: [{ key: 'business_code', label: '供应商编号' }],
            rows: [{ ...base, row: 1, business_code: 'SUP-1', entity_ref: ref(1), action: 'delete', result: 'delete', before: { business_code: 'SUP-1' } }],
          });
          assert(cells(1)[3].includes('删除后不再存在'), '④: 真正删除的行仍写“删除后不再存在”');
          assert(ack(), '④: 可以删除时照常要勾选核对');
          assert.equal(btn('确认删除').attributes['data-reason'], '请先核对并勾选确认项。');
          host.unmount();
        }

        // ⑤ 全局日历文件：已有设置的日期不再显示“关联数”一列；新增需核对的日期也计入“需额外核对的行”，可提交时照常要勾选。
        {
          const day = { date: '日期', day_type: '类型', shift_hours: '工时' };
          const host = await open(R.createElement(ResourceFileActionFlow, { mode: 'import', request, contract: CalendarFile.create('work_calendar'), settlement: idleSettlement, onClose() {}, onCommitted() {} }), {
            operation: 'work_calendar.import', can_confirm: true, summary: summary({ new: 1, update: 1 }),
            columns: Object.entries(day).map(([key, label]) => ({ key, label })),
            rows: [
              { ...base, row: 2, business_code: '2026-12-05', action: 'create', result: 'new', requires_confirmation: true, reference_count: 0,
                after: { date: '2026-12-05', day_type: '假期', shift_hours: '3' }, notes: ['这一天是假期但安排了工时。'] },
              { ...base, row: 3, business_code: '2026-12-06', action: 'update', result: 'update', reference_count: 1,
                before: { date: '2026-12-06', day_type: '工作日', shift_hours: '8' }, after: { date: '2026-12-06', day_type: '工作日', shift_hours: '4' },
                changes: { shift_hours: { before: '8', after: '4' } } },
            ],
          });
          sameJson(headers(), ['行号', '工作日历 / 结果', '修改前', '修改后'], '⑤: 日历预检不显示关联数一列');
          assert.equal(cells(3).length, 4, '⑤: 日历预检行不带关联数格');
          assert(!sb.document.body.textContent.includes('1 项'), '⑤: 已有设置的日期不再显示“1 项”');
          sameJson(filterOptions(), ['全部 2 行', '拒绝行 0', '需额外核对的行 1'], '⑤: 新增需核对的日期也计入');
          assert(ack(), '⑤: 可提交且有需核对的行时照常要勾选');
          assert(sb.document.body.textContent.includes('已核对这些日期的修改前后内容，确认这些更新。'));
          host.unmount();
        }

        // ⑥ 物料导入照旧：在用物料的更新要额外核对，显示关联数与核对提示，勾选前不能确认。
        {
          const host = await open(R.createElement(ResourceMaterialActions, { mode: 'import', request, settlement: idleSettlement, onClose() {}, onCommitted() {} }), {
            operation: 'material.import', can_confirm: true, summary: summary({ update: 1 }),
            rows: [{ ...base, row: 2, business_code: 'MAT-1', action: 'update', result: 'update', requires_confirmation: true, reference_count: 2,
              before: { business_code: 'MAT-1', spec: '旧' }, after: { business_code: 'MAT-1', spec: '新' }, changes: { spec: { before: '旧', after: '新' } } }],
          });
          assert(headers().includes('关联数'), '⑥: 物料预检保留关联数一列');
          assert.equal(cells(2)[4], '2 项');
          assert(sb.document.body.textContent.includes('涉及已有物料需求，需核对修改前后内容。'), '⑥: 物料核对提示不变');
          sameJson(filterOptions(), ['全部 1 行', '拒绝行 0', '需额外核对的行 1']);
          assert(ack() && sb.document.body.textContent.includes('已核对在用物料的修改前后内容，确认这些更新。'), '⑥: 物料核对勾选不变');
          assert.equal(btn('确认导入').attributes['data-reason'], '请先核对并勾选确认项。');
          sb.change(ack(), '', true);
          assert.equal(btn('确认导入').attributes['data-reason'], '', '⑥: 勾选后可以确认');
          host.unmount();
        }

        // ⑦ 物料导入混合批：被拒的在用物料改单位，“修改后”保留文件拟改的值并标明本行不写入；没写编号的行关联数未知，显示“—”；
        //    新编号是真实的 0 项；合法的在用物料更新照旧要核对，但整批不能提交，不引导勾选。
        {
          const host = await open(R.createElement(ResourceMaterialActions, { mode: 'import', request, settlement: idleSettlement, onClose() {}, onCommitted() {} }), {
            operation: 'material.import', can_confirm: false, summary: summary({ new: 1, update: 1, rejected: 2 }),
            rows: [
              { ...base, row: 2, business_code: 'MAT-1', action: 'update', result: 'rejected', reference_count: 1,
                before: { business_code: 'MAT-1', unit: 'kg' }, after: { business_code: 'MAT-1', unit: '件' },
                errors: [{ row: 2, field: 'unit', code: 'constraint_conflict', message: '已被批次物料需求引用的物料不能修改单位。' }] },
              { ...base, row: 3, business_code: null, action: null, result: 'rejected', reference_count: null,
                errors: [{ row: 3, field: 'business_code', code: 'invalid_input', message: '这一项必须填文字。' }] },
              { ...base, row: 4, business_code: 'MAT-NEW', action: 'create', result: 'new', after: { business_code: 'MAT-NEW', label: '新料' } },
              { ...base, row: 5, business_code: 'MAT-2', action: 'update', result: 'update', requires_confirmation: true, reference_count: 2,
                before: { business_code: 'MAT-2', spec: '旧' }, after: { business_code: 'MAT-2', spec: '新' }, changes: { spec: { before: '旧', after: '新' } } },
            ],
          });
          const proposed = cells(2);
          assert(proposed[3].includes('文件拟改，本行不写入') && proposed[3].includes('件'), '⑦: 被拒行保留文件拟改的值，并标明本行不写入');
          assert(sb.document.body.textContent.includes('第 2 行 · 单位：已被批次物料需求引用的物料不能修改单位。'), '⑦: 单位锁定错误按文件列键显示“单位”');
          assert(proposed[2].includes('kg'), '⑦: 被拒行照常显示原值供对照');
          assert.equal(proposed[4], '1 项');
          assert.equal(cells(3)[3], '未形成可提交内容', '⑦: 没写编号的被拒行沿用原来的说法');
          assert.equal(cells(3)[4], '—', '⑦: 认不出是哪一条物料，关联数未知');
          assert.equal(cells(4)[4], '0 项', '⑦: 新编号没有任何需求，是真实的 0');
          for (const number of [4, 5]) assert(!cells(number)[3].includes('文件拟改'), '⑦: 合法的行照旧显示预案');
          sameJson(filterOptions(), ['全部 4 行', '拒绝行 2', '需额外核对的行 1'], '⑦: 只有合法的在用物料更新计入核对');
          assert(!ack(), '⑦: 整批不能提交时不出现核对勾选');
          host.unmount();
        }

        // ⑧ 关系文件：“操作”格只填了空格，动作没认出来，“修改后”说动作未识别，不说成新增或更新；
        //    另一行技能格写错，请求的动作照常说明；两行都按认出的工号显示同一个授权数。
        {
          const host = await open(flow('import', RelationFile.create('operator_machine')), {
            operation: 'operator_machine.import', can_confirm: false, summary: summary({ rejected: 2 }),
            columns: [{ key: 'operator_code', label: '工号' }, { key: 'machine_code', label: '设备编号' }, { key: 'skill_level', label: '技能等级' },
              { key: 'action', label: '操作' }],
            rows: [
              { ...base, row: 2, business_code: 'O1 / M2', action: null, result: 'rejected', reference_count: 1,
                errors: [{ row: 2, field: 'action', code: 'invalid_input', message: '这一格只填了空格。请删除空格，按这一列的填写说明填写。' }] },
              { ...base, row: 3, business_code: 'O1 / M1', action: 'upsert', result: 'rejected', reference_count: 1,
                before: { operator_code: 'O1', machine_code: 'M1', skill_level: 'normal' },
                errors: [{ row: 3, field: 'skill_level', code: 'invalid_input', message: '“技能等级”只能填：初级 / 普通 / 熟练。' }] },
            ],
          });
          assert.equal(cells(2)[3], '动作未识别，未通过检查，不会写入', '⑧: “操作”格没认出来就说动作未识别');
          assert.equal(cells(3)[3], '要新增或更新，未通过检查，不会写入', '⑧: 没有拟值的被拒行沿用原来的说法');
          assert(cells(3)[2].includes('普通'), '⑧: 被拒行照常显示认出的原关系');
          sameJson([cells(2)[4], cells(3)[4]], ['1 项', '1 项'], '⑧: 同一个人两行显示同一个授权数');
          assert(sb.document.body.textContent.includes('第 2 行 · 操作：这一格只填了空格。请删除空格，按这一列的填写说明填写。'));
          host.unmount();
        }
        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True


def test_supplier_file_preview_shows_default_days_as_stored_so_a_sub_display_change_still_reads_as_changed():
    """供应商文件把默认周期 0.3333 天改成 0.333333 天：这一行要额外核对，修改前后两格按原值显示，读得出确实改了
    （截到 4 位小数时两格同为“0.3333 天”，却要求用户核对改动）。用真实的格式化模块渲染。"""
    report = _run_node(
        _SANDBOX_PREAMBLE
        + r"""
        const sb = createSandbox({});
        const R = sb.ctx.React;
        sb.ctx.__wbStubs = {
          'shared/network/transport.js': { types: { csv: 'text/csv', xlsx: 'application/xlsx' } },
          'ResourceControls.jsx': controlsStub(R),
          'WorkbenchTerms.js': { skill_levels: {}, primary_machine: {} },
        };
        const getMod = sb.load(['shared/contract/kit.js', 'resource-contract.js', 'WorkbenchFormat.js', 'ResourceMaterialContract.js',
          'ResourceFileContract.js', 'ResourceMaterialPreview.jsx']);
        const { ResourceMaterialPreview } = getMod('ResourceMaterialPreview.jsx');
        const contract = getMod('ResourceFileContract.js').default.create('supplier');
        const host = sb.mount(R.createElement(ResourceMaterialPreview, { mode: 'import', contract, label: '供应商', data: {
          preview_ref: tok('p'), summary: { new: 0, update: 1, unchanged: 0, delete: 0, rejected: 0 },
          columns: [{ key: 'business_code', label: '供应商编号' }, { key: 'default_days', label: '默认周期（天）' }],
          rows: [{ row: 2, entity_ref: ref(1), business_code: 'SUP-A', action: 'update', result: 'update', requires_confirmation: true,
            before: { business_code: 'SUP-A', default_days: 0.3333 }, after: { business_code: 'SUP-A', default_days: 0.333333 },
            changes: { default_days: { before: 0.3333, after: 0.333333 } }, errors: [], notes: [], reference_count: 0, reference_fields: [] }],
        } }));
        const row = sb.document.find(n => n.tagName === 'TR' && n.attributes['data-resource-row'] === '2');
        const changed = cell => cell.querySelectorAll('dd.rm-changed').map(n => n.textContent);
        const [before, after] = [row.childNodes[2], row.childNodes[3]].map(changed);
        sameJson([before, after], [['0.3333 天'], ['0.333333 天']], '修改前后的默认周期按原值显示，两格不同');
        host.unmount();
        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True


def test_shift_profile_pattern_keeps_a_cleared_work_day_empty_and_save_points_at_that_day():
    report = _run_node(
        _SANDBOX_PREAMBLE
        + r"""
        // 真实的目录维护窗、班次档编辑器、工作时段控件与命令会话，只替换资源读写；保存由后端准入逐日时段。
        let keySeq = 0;
        const emptyWorkDay = '工作日请至少填写一个工作时段，或明确改为休息日。';
        const commands = [];
        const shiftRef = ref(2101);
        const entity = { ref: shiftRef, kind: 'shift_profile', business_code: 'S1', label: '轮班', status: 'active', issues: [],
          fields: { anchor_date: '2026-12-01', cycle_days: 2, remark: null, pattern: [
            { day_offset: 0, is_rest: false, periods: [{ start: '10:00', end: '16:00', day_offset: 0 }] },
            { day_offset: 1, is_rest: true, periods: [] }] },
          relationships: { operator_count: 0 },
          write_context: { write_token: tok('w'), capabilities: { 'shift_profile.update': true, 'shift_profile.delete': true }, blocked_reasons: [] } };
        const api = {
          list: async () => sb.arrive({ meta: { snapshot_ref: tok('l') }, warnings: [], data: { entities: [entity], page: { number: 1, size: 20, total: 1, pages: 1 },
            create_context: { write_token: tok('c'), capabilities: { 'shift_profile.create': true }, blocked_reasons: [] } } }),
          detail: async () => sb.arrive({ meta: { snapshot_ref: tok('d') }, warnings: [], data: entity }),
          calendarDefaults: async () => ({ data: { periods: [{ start: '08:30', end: '11:50', day_offset: 0 }, { start: '13:30', end: '17:30', day_offset: 0 }] } }),
          // 后端班次档准入（core/models/workbench_resource_input.py）把工作日空时段指在那一天的 fields.pattern.<i>.periods。
          command: async (kind, action, entityRef, body) => {
            commands.push(body.input);
            throw getMod('shared/contract/kit.js').failure(emptyWorkDay, { status: 422, code: 'invalid_input', confirmedUncommitted: true,
              fields: [{ path: 'fields.pattern.0.periods', message: emptyWorkDay }] });
          },
        };
        const sb = createSandbox({});
        const R = sb.ctx.React;
        sb.ctx.__wbStubs = {
          'shared/network/transport.js': { requestKey: p => p + '-' + (++keySeq).toString(16).padStart(48, '0') },
          'resource-api.js': { forNamespace: () => api },
          'ResourceControls.jsx': controlsStub(R),
          'ResourceForms.jsx': { Feedback: () => null },
          'WorkbenchGuards.js': { useDirtyGuard: () => 'shift-pattern', confirmLeave: async () => true },
          'WorkbenchFormat.js': { number: String, date: String, dateTime: String },
          'WorkbenchTerms.js': { refresh_latest: '刷新最新资料', accept_latest: '采用最新资料', outcomes: { stale: '当前资料已变化，请先刷新。', done: String } },
          'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
        };
        const getMod = sb.load(['shared/contract/kit.js', 'resource-contract.js', 'shared/session/command-session.js', 'shared/session/query.js',
          'shared/session/preview-session.js', 'shared/session/write-basis.js', 'shared/session/subject-lifecycle.js',
          'WorkbenchFormat.js', 'CalendarContract.js', 'WorkPeriodFields.jsx', 'ResourceCatalogModel.js', 'ResourceCatalogEditor.jsx', 'ResourceCatalog.jsx']);
        const { ResourceCatalog } = getMod('ResourceCatalog.jsx');
        const host = sb.mount(R.createElement(ResourceCatalog, { kind: 'shift_profile', onClose() {}, onCommitted() {} }));
        await sb.turns(4);
        sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '编辑 S1'));
        await sb.turns(4);
        const day = index => sb.document.find(n => n.attributes && n.attributes['aria-label'] === '第 ' + index + ' 天工作时段');
        const arrange = (index, value) => sb.change(sb.document.find(n => n.tagName === 'SELECT' && n.attributes['aria-label'] === '第 ' + index + ' 天工作安排'), value);
        const segments = index => day(index).findAll(n => n.tagName === 'INPUT' && n.attributes.type === 'time').map(n => n.value);
        const button = (within, text) => within.find(n => n.tagName === 'BUTTON' && n.textContent === text);

        // 第 1 天原为工作日：移除唯一一段，切休息再切工作，仍是用户明确清空的空时段，不复活默认时段。
        sameJson(segments(1), ['10:00', '16:00']);
        sb.click(button(day(1), '移除第 1 段'));
        arrange(1, 'rest');
        arrange(1, 'work');
        sameJson(segments(1), [], '第 1 天：用户清空的时段切休息再切工作后保持为空');
        // 第 2 天原为休息、还没有工作草稿：第一次切工作带默认时段；之后改动往返保留。
        arrange(2, 'work');
        sameJson(segments(2), ['08:30', '11:50', '13:30', '17:30'], '第 2 天：原休息日第一次切工作带默认时段');
        sb.click(button(day(2), '移除第 2 段'));
        arrange(2, 'rest');
        arrange(2, 'work');
        sameJson(segments(2), ['08:30', '11:50'], '第 2 天：往返保留用户改过的时段');

        // 直接保存：本机不判时段规则，逐日时段原样提交（第 1 天仍是空时段，不补成默认时段）；后端 422 指在第 1 天的时段，
        // 由第 1 天的时段控件认领，第 2 天不受牵连，草稿原样保留可继续改。
        sb.submitForm(sb.document.find(n => n.tagName === 'FORM'));
        await sb.turns(4);
        assert.equal(commands.length, 1, '逐日时段交后端准入');
        sameJson(commands[0].fields.pattern.map(row => [row.is_rest, row.periods.length]), [[false, 0], [false, 1]], '提交的就是用户填写的逐日时段');
        assert(day(1).textContent.includes(emptyWorkDay), '错误显示在第 1 天');
        assert(!day(2).textContent.includes(emptyWorkDay), '第 2 天不受牵连');
        sameJson([segments(1), segments(2)], [[], ['08:30', '11:50']], '被拒后逐日草稿原样保留');
        host.unmount();
        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True
