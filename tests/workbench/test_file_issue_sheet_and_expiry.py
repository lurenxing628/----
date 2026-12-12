"""文件预检窗的问题清单 409 撤票与报工窗到期/文案统一契约（flow-3）。"""

from tests.workbench.test_workbench_editor_lifecycle_contract import _SANDBOX_PREAMBLE, _run_node


def test_flow3_ten_table_issue_sheet_expired_wording_is_neutral_http(app_client):
    """十表共用问题单下载过期 409 只报告中性文案，不点名在保留源终态已被撤掉的按钮。"""
    resp = app_client.get(
        "/api/workbench/v1/imports/material/import-errors",
        query_string={"preview_ref": "0" * 32},
    )
    assert resp.status_code == 409
    body = resp.get_json()
    assert body["error"]["code"] == "snapshot_stale"
    assert body["error"]["message"] == "预检结果已过期，问题清单没有下载。"
    assert "重新预检" not in body["error"]["message"]
    assert "下载问题清单" not in body["error"]["message"]


def test_flow3_issue_sheet_409_withdrawal_for_resource_and_process():
    """flow-3：十张资料、工艺表下载问题清单 409 按本次 preview_ref 撤票（未剔行可重传，已剔行换文件）；网络失败不撤票可重试；晚到 409 隔离。"""
    report = _run_node(
        _SANDBOX_PREAMBLE
        + r"""
        let keySeq = 0;
        const queue = [], sheetQueue = [];
        const take = q => { const next = q.shift(); if (next instanceof Error) throw next; return typeof next === 'function' ? next() : next; };
        const expiresAt = new Date(Date.now() + 600000).toISOString();
        const row = (number, err = null) => ({ row: number, business_code: 'C-' + number, entity_ref: null, action: 'create',
          result: err ? 'rejected' : 'new', before: null, after: {}, changes: {}, notes: [], reference_fields: [], reference_count: 0,
          requires_confirmation: false, errors: err ? [{ row: number, field: 'business_code', code: 'invalid_input', message: err }] : [] });
        const matPreview = (token, rows) => ({ meta: { snapshot_ref: null }, warnings: [], data: {
          preview_ref: token, operation: 'material.import', expires_at: expiresAt, can_confirm: rows.every(r => !r.errors.length),
          summary: { rejected: rows.filter(r => r.errors.length).length }, rows,
          write_context: { write_token: token, capabilities: { 'material.import': true }, blocked_reasons: [] } } });
        const routePreview = (token, rows) => ({ meta: { snapshot_ref: null }, warnings: [], data: {
          preview_ref: token, operation: 'process_route.import', expires_at: expiresAt, can_confirm: false, instructions: '说明',
          summary: { rejected: rows.filter(r => r.errors.length).length }, rows,
          write_context: { write_token: token, capabilities: { 'process_route.import': false }, blocked_reasons: [] } } });

        const stale409 = () => Object.assign(new Error('预检结果已过期，问题清单没有下载。'),
          { status: 409, code: 'snapshot_stale', confirmedUncommitted: true, fields: [] });
        const net500 = () => Object.assign(new Error('读取失败，请重试。'), { status: 500, code: 'request_failed', confirmedUncommitted: false, fields: [] });

        const sb = createSandbox({});
        const R = sb.ctx.React;
        sb.ctx.FormData = class { constructor() { this.fields = new Map(); } append(k, v) { this.fields.set(k, v); } get(k) { return this.fields.get(k); } };
        sb.ctx.__wbStubs = {
          'shared/network/transport.js': {
            requestKey: p => p + '-' + (++keySeq).toString(16).padStart(48, '0'),
            types: { csv: 'text/csv', xlsx: 'application/xlsx' },
            download: async (_p, _query, options) => take(sheetQueue)(options.signal),
            saveBlob() {},
          },
          'resource-api.js': { forNamespace: () => ({
            list: async () => ({ meta: { snapshot_ref: tok('t') }, warnings: [], data: {} }),
            preview: async () => take(queue),
            command: async () => { throw new Error('不提交'); },
          }) },
          'ProcessAPI.js': {
            list: async () => ({ meta: { snapshot_ref: tok('t') }, warnings: [], data: {} }),
            detail: async () => ({ meta: { snapshot_ref: tok('t') }, warnings: [], data: {} }),
            filePreview: async () => take(queue),
            command: async () => { throw new Error('不提交'); },
          },
          'ProcessFilePreview.jsx': { ProcessFilePreview: () => null, ProcessFileReceipt: () => null },
          'ResourceControls.jsx': controlsStub(R),
          'ResourceForms.jsx': { Feedback: () => null },
          'ResourceMaterialPreview.jsx': () => null,
          'WorkbenchGuards.js': { useDirtyGuard: () => 'flow3', confirmLeave: async () => true },
          'WorkbenchFormat.js': { number: String, dateTime: String },
          'WorkbenchTerms.js': { download_started: name => '已下载：' + name },
          'WorkbenchReferences.jsx': { WorkbenchReference: () => null, errorText: e => e.message },
        };
        const getMod = sb.load([
          'shared/contract/kit.js', 'resource-contract.js', 'shared/session/write-basis.js', 'shared/session/subject-lifecycle.js',
          'shared/session/command-session.js', 'shared/session/query.js', 'shared/session/preview-session.js',
          'shared/ui/file-input.js', 'shared/session/useImportFlow.js', 'shared/ui/ImportDialogShell.jsx',
          'ResourceMaterialContract.js', 'ProcessActionContract.js', 'ProcessFileContract.js',
          'ResourceMaterialActions.jsx', 'ProcessFileActions.jsx',
        ]);
        const { ResourceMaterialActions } = getMod('ResourceMaterialActions.jsx');
        const { ProcessFileActions } = getMod('ProcessFileActions.jsx');
        // 宿主的写后读结算与问题清单撤票链路正交（本用例不提交）：直挂组件时交空闲态。
        const idleSettlement = { loading: false, done: false, error: null, retry() {}, dismiss: () => true };
        const btn = text => sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === text) || null;
        const shows = text => sb.document.body.textContent.includes(text);
        const xlsx = name => ({ name, size: 16, slice: () => ({ arrayBuffer: async () => new Uint8Array([80, 75, 3, 4]).buffer }) });
        const pick = file => {
          const input = sb.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'file');
          sb.ctx.ReactDOM.flushSync(() => sb.handlers(input).onChange({ target: { files: [file], value: file.name }, currentTarget: input }));
        };

        // (a) 资料表未剔行：网络 500 不撤票可重试；下载 409 撤票但保留本机文件允许「重新预检」重新上传；晚到 409 不撤新票。
        {
          const host = sb.mount(R.createElement(ResourceMaterialActions, {
            mode: 'import', request: { snapshot_ref: tok('s'), scope: { size: 20 }, refs: [] }, settlement: idleSettlement, onClose() {}, onCommitted() {},
          }));
          pick(xlsx('物料.xlsx'));
          queue.push(matPreview(tok('1'), [row(2, '缺名称'), row(3)]));
          sb.click(btn('开始预检')); await sb.turns(4);

          sheetQueue.push(() => async () => { throw net500(); });
          sb.click(btn('下载问题清单')); await sb.turns(4);
          assert(Boolean(btn('下载问题清单')) && Boolean(btn('确认导入')), '(a): 500 不撤票，可重试下载');

          let rejectSlow = null;
          sheetQueue.push(() => () => new Promise((_res, rej) => { rejectSlow = () => rej(stale409()); }));
          sb.click(btn('下载问题清单')); await sb.turns(2);
          queue.push(matPreview(tok('2'), [row(2, '缺名称'), row(3)]));
          sb.click(btn('重新预检')); await sb.turns(4);
          rejectSlow(); await sb.turns(4);
          assert(Boolean(btn('下载问题清单')) && Boolean(btn('确认导入')), '(a): 晚到的 P1 409 绝不撤下新票 P2');

          sheetQueue.push(() => async () => { throw stale409(); });
          sb.click(btn('下载问题清单')); await sb.turns(4);
          assert(!btn('下载问题清单') && !btn('确认导入'), '(a): 当前票 409 撤票');
          assert(shows('预检结果已过期，问题清单没有下载'), '(a): 显示 409 错误');
          assert(Boolean(btn('重新预检')), '(a): 未剔行仍有本机原文件，允许重新预检');
          queue.push(matPreview(tok('3'), [row(2, '缺名称'), row(3)]));
          sb.click(btn('重新预检')); await sb.turns(4);
          assert(Boolean(btn('下载问题清单')), '(a): 重新上传拿到 P3 恢复可用');

          // (b) 已剔行后再遇到下载 409：撤票并结束保留源，只留「更换文件」且不指引已撤掉按钮，模板格式切换正交独立保持可用。
          queue.push(matPreview(tok('4'), [row(3, '库里已冲突')]));
          sb.click(btn('剔除报错行后重新预检')); await sb.turns(4);
          sheetQueue.push(() => async () => { throw stale409(); });
          sb.click(btn('下载问题清单')); await sb.turns(4);
          assert(!btn('下载问题清单') && !btn('确认导入') && !btn('重新预检') && !btn('开始预检'), '(b): 已剔行后下载 409 撤票并结束来源');
          assert(Boolean(btn('更换文件')), '(b): 已剔行后下载 409 只留更换文件');
          assert(shows('预检结果已过期，问题清单没有下载。') && !shows('请重新预检后再点'), '(b): 中性失效文案不点名已撤按钮');
          assert.equal(btn('Excel (.xlsx)').disabled, false, '(b): 保留源结束后模板格式切换正交独立保持可用');
          host.unmount();
        }

        // (c) 工艺表（ProcessFileActions）：500 不撤票；409 按本次 preview_ref 撤票并保留「重新预检」；晚到 409 不撤新票。
        {
          const host = sb.mount(R.createElement(ProcessFileActions, {
            kind: 'route', mode: 'import', request: { snapshot_ref: tok('s'), scope: {}, refs: [], page_size: 20 },
            settlement: idleSettlement, onClose() {}, onCommitted() {},
          }));
          pick(xlsx('工艺路线.xlsx'));
          queue.push(routePreview(tok('5'), [row(2, '工序号 20 重复')]));
          sb.click(btn('开始预检')); await sb.turns(4);

          sheetQueue.push(() => async () => { throw net500(); });
          sb.click(btn('下载问题清单')); await sb.turns(4);
          assert(Boolean(btn('下载问题清单')), '(c): 工艺窗 500 不撤票');

          let rejectSlow = null;
          sheetQueue.push(() => () => new Promise((_res, rej) => { rejectSlow = () => rej(stale409()); }));
          sb.click(btn('下载问题清单')); await sb.turns(2);
          queue.push(routePreview(tok('6'), [row(2, '工序号 20 重复')]));
          sb.click(btn('重新预检')); await sb.turns(4);
          rejectSlow(); await sb.turns(4);
          assert(Boolean(btn('下载问题清单')), '(c): 工艺窗晚到 409 不撤新票');

          sheetQueue.push(() => async () => { throw stale409(); });
          sb.click(btn('下载问题清单')); await sb.turns(4);
          assert(!btn('下载问题清单') && !btn('确认导入'), '(c): 工艺窗当前票 409 撤票');
          assert(Boolean(btn('重新预检')), '(c): 工艺窗撤票后允许重新预检');
          host.unmount();
        }

        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True


def test_flow3_field_files_expiry_409_and_recheck_label():
    """flow-3 报工窗：消费顶层 expires_at 到期同时停用下载与首次确认、停掉预检通过并保留重新预检与未决原键重放；下载 409 撤票；撤票后统一叫「重新预检」。"""
    report = _run_node(
        _SANDBOX_PREAMBLE
        + r"""
        let keySeq = 0, nowMs = Date.parse('2026-12-04T10:00:00Z');
        const previewCalls = [], errorDownloads = [], commands = [];
        const previewQueue = [], errorQueue = [], downloadQueue = [], cmdQueue = [];
        const take = q => { const next = q.shift(); if (next instanceof Error) throw next; return typeof next === 'function' ? next() : next; };
        const fieldPreview = (token, { canConfirm = true, hasError = false, ttlMs = 600000 } = {}) => ({
          data: {
            preview_ref: token, expires_at: new Date(nowMs + ttlMs).toISOString(), can_confirm: canConfirm,
            write_context: { write_token: token },
            rows: hasError ? [{ row: 2, result: 'rejected', delta: { fields: [], summary: '校验未通过，不写入' }, errors: [{ message: '设备不存在', conflicts: [] }] }] : [],
            summary: { total: 1, changed: canConfirm ? 1 : 0, unchanged: 0, blank: 0, rejected: hasError ? 1 : 0 },
          }
        });
        const sb = createSandbox({});
        const R = sb.ctx.React;
        const OrigDate = sb.ctx.Date;
        sb.ctx.Date = class extends OrigDate { constructor(...a) { super(...(a.length ? a : [nowMs])); } static now() { return nowMs; } };
        const api = {
          previewFile: async file => { previewCalls.push(file.name); return take(previewQueue); },
          download: async () => take(downloadQueue),
          command: async (_k, _a, _r, body) => { commands.push(body); return take(cmdQueue); },
        };
        sb.ctx.__wbStubs = {
          'FieldAPI.js': api,
          'shared/network/transport.js': {
            requestKey: p => p + '-' + (++keySeq).toString(16).padStart(48, '0'),
            types: { csv: 'text/csv', xlsx: 'application/xlsx' },
            download: async (p, query, options) => {
              errorDownloads.push({ path: p, preview_ref: query.preview_ref });
              return take(errorQueue)(options.signal);
            },
            saveBlob() {},
          },
          'ResourceControls.jsx': controlsStub(R),
          'WorkbenchGuards.js': { useDirtyGuard: () => 'field-flow3', confirmLeave: async () => true },
          'WorkbenchFormat.js': { dateTime: String, number: String },
          'WorkbenchTerms.js': { outcomes: { done: x => x + '完成' } },
          'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
        };
        const getMod = sb.load([
          'shared/contract/kit.js', 'resource-contract.js', 'shared/session/write-basis.js', 'shared/session/subject-lifecycle.js',
          'shared/session/command-session.js', 'shared/session/query.js', 'shared/session/preview-session.js',
          'shared/ui/file-input.js', 'shared/session/useImportFlow.js', 'shared/ui/ImportDialogShell.jsx',
          'shared/session/write-settlement.js', 'shared/ui/SavedResult.jsx',
          'FieldContract.js', 'FieldControls.jsx', 'FieldFiles.jsx',
        ]);
        const { useCommand } = getMod('shared/session/command-session.js');
        const { FieldFiles } = getMod('FieldFiles.jsx');
        // 导入确收后 FieldFiles 自己按 reload 写后读结算：读回进行中锁关窗，读到才经 onImported 交回提示并关窗。
        let reloadImpl = async () => {};
        const imported = [], closed = [];
        function Host() {
          const command = useCommand(api);
          return R.createElement(FieldFiles, { scope: {}, snapshot: tok('s'), onRefreshSnapshot: async () => tok('t'), command,
            reload: () => reloadImpl(), onImported: (...args) => imported.push(args), onClose: () => closed.push(true) });
        }
        const btn = text => sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === text) || null;
        const shows = text => sb.document.body.textContent.includes(text);
        const pick = name => {
          const input = sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '报工 XLSX 文件');
          sb.ctx.ReactDOM.flushSync(() => sb.handlers(input).onChange({ target: { files: [{ name, size: 100 }], value: name }, currentTarget: input }));
        };

        // (a) 合格文件到期：停掉“预检通过”和首次确认，提供「重新预检」，且文件卡副标题随初选 / 预检通过 / 到期 / 重检同步变化。
        {
          const host = sb.mount(R.createElement(Host));
          pick('报工合格.xlsx');
          assert(Boolean(btn('开始预检')), '(a): 首次选文件显示开始预检');
          assert(shows('100 字节 · 已选待预检'), '(a): 初选文件卡副标题为已选待预检');
          previewQueue.push(fieldPreview(tok('1'), { canConfirm: true, ttlMs: 30 }));
          sb.click(btn('开始预检')); await sb.turns(4);
          assert(shows('XLSX · 1 行 · 预检通过，尚未写入报工') && !shows('已选待预检'), '(a): 预检通过后文件卡副标题切为预检通过');
          assert(shows('预检通过，尚未写入报工。') && !btn('确认导入').disabled, '(a): 未过期时可确认');
          nowMs += 40;
          await new Promise(r => setTimeout(r, 50));
          await sb.turns(4);
          assert(shows('XLSX · 1 行 · 预检已过期，请重新预检'), '(a): 到期后文件卡副标题切为预检已过期');
          assert(!shows('预检通过，尚未写入报工。'), '(a): 到期后不能继续显示预检通过');
          assert(btn('确认导入').disabled, '(a): 到期后停用首次确认');
          assert(Boolean(btn('重新预检')) && !btn('重新预检').disabled, '(a): 到期后提供重新预检');
          previewQueue.push(fieldPreview(tok('2'), { canConfirm: true, ttlMs: 600000 }));
          sb.click(btn('重新预检')); await sb.turns(4);
          assert(shows('XLSX · 1 行 · 预检通过，尚未写入报工') && !btn('确认导入').disabled, '(a): 重新预检拿新票恢复可确认');
          // 全空/无变更（canConfirm=false 且 rejected=0）副标题、状态行、确认按钮 reason 三处口径一致，且不渲染「下载问题清单」
          previewQueue.push(fieldPreview(tok('b'), { canConfirm: false, hasError: false, ttlMs: 600000 }));
          sb.click(btn('重新预检')); await sb.turns(4);
          assert(shows('XLSX · 1 行 · 没有可导入的实际记录'), '(a): 无可导入记录时文件卡副标题同步');
          assert(shows('没有可导入的实际记录，未写入报工。'), '(a): 无可导入记录时状态行同步');
          assert.equal(btn('确认导入').disabled, true, '(a): 无可导入记录时确认按钮禁用');
          assert.equal(btn('确认导入').attributes['data-reason'], '没有可导入的实际记录，未写入报工。', '(a): 无可导入记录时确认按钮 reason 精确单义');
          assert.equal(btn('下载问题清单'), null, '(a): rejected=0 时不渲染下载问题清单按钮');
          host.unmount();
        }

        // (b) 问题文件走共用 useIssueSheet（/api/workbench/v1/execution/files/errors）：到期禁用下载；500 不撤票可重试；晚到 409 不撤新票；当前票 409 撤票且副标题切为重检态。
        {
          errorDownloads.length = 0;
          const host = sb.mount(R.createElement(Host));
          pick('报工有问题.xlsx');
          previewQueue.push(fieldPreview(tok('3'), { canConfirm: false, hasError: true, ttlMs: 30 }));
          sb.click(btn('开始预检')); await sb.turns(4);
          assert(shows('XLSX · 1 行 · 存在未通过检查的行') && !shows('已选待预检'), '(b): 有报错行时文件卡副标题同步');
          assert(shows('预检未通过，未写入任何报工。'), '(b): 有报错行时状态行同步');
          assert.equal(btn('确认导入').disabled, true, '(b): 有报错行时确认按钮禁用');
          assert.equal(btn('确认导入').attributes['data-reason'], '文件存在未通过检查的行，未写入任何报工。', '(b): 有报错行时确认按钮 reason 精确单义');
          assert(!btn('下载问题清单').disabled, '(b): 未过期可下载问题清单');
          nowMs += 40;
          await new Promise(r => setTimeout(r, 50));
          await sb.turns(4);
          assert(shows('XLSX · 1 行 · 预检已过期，请重新预检'), '(b): 问题文件到期后副标题切为已过期');
          assert(btn('下载问题清单').disabled, '(b): 到期同时停用问题清单下载');
          assert.equal(errorDownloads.length, 0, '(b): 到期后不会发出旧票下载请求');
          previewQueue.push(fieldPreview(tok('4'), { canConfirm: false, hasError: true, ttlMs: 600000 }));
          sb.click(btn('重新预检')); await sb.turns(4);
          errorQueue.push(() => async () => { throw Object.assign(new Error('服务暂不可用'), { status: 500, code: 'service_unavailable', confirmedUncommitted: false }); });
          sb.click(btn('下载问题清单')); await sb.turns(4);
          assert.deepEqual(errorDownloads[0], { path: '/api/workbench/v1/execution/files/errors', preview_ref: tok('4') }, '(b): 通过 useIssueSheet 访问报工问题清单接口');
          assert(Boolean(btn('下载问题清单')) && !btn('下载问题清单').disabled, '(b): 500 不撤票可重试下载');
          assert(shows('XLSX · 1 行 · 存在未通过检查的行'), '(b): 500 保票时文件卡副标题保持预检状态');
          let rejectSlow = null;
          errorQueue.push(() => () => new Promise((_res, rej) => { rejectSlow = () => rej(Object.assign(new Error('预检结果已过期，数据没有改动。请重新预检。'), { status: 409, code: 'snapshot_stale', confirmedUncommitted: true })); }));
          sb.click(btn('下载问题清单')); await sb.turns(2);
          previewQueue.push(fieldPreview(tok('a'), { canConfirm: false, hasError: true, ttlMs: 600000 }));
          sb.click(btn('重新预检')); await sb.turns(4);
          rejectSlow(); await sb.turns(4);
          assert(Boolean(btn('下载问题清单')) && shows('XLSX · 1 行 · 存在未通过检查的行'), '(b): 晚到 409 不撤新票');
          errorQueue.push(() => async () => { throw Object.assign(new Error('预检结果已过期，数据没有改动。请重新预检。'), { status: 409, code: 'snapshot_stale', confirmedUncommitted: true }); });
          sb.click(btn('下载问题清单')); await sb.turns(4);
          assert(!btn('下载问题清单') && !btn('确认导入'), '(b): 下载 409 按票撤下旧预检');
          assert(Boolean(btn('重新预检')) && !btn('开始预检'), '(b): 撤票后按钮统一叫「重新预检」');
          assert(shows('上次预检已失效或未通过，请重新预检或更换文件'), '(b): 问题单 409 撤票后文件卡副标题切为重检态');
          pick('新报工.xlsx');
          assert(Boolean(btn('开始预检')) && !btn('重新预检'), '(b): 换文件后回到「开始预检」');
          assert(shows('100 字节 · 已选待预检') && !shows('上次预检已失效或未通过'), '(b): 换文件后文件卡副标题回到已选待预检');
          host.unmount();
        }

        // (c) 确认被 409 stale_write 拒撤票后页脚同样叫「重新预检」且文件卡副标题切为重检态；确认结果未知（unconfirmed）时到期保留原键重放。
        {
          commands.length = 0;
          const host = sb.mount(R.createElement(Host));
          pick('报工重放.xlsx');
          previewQueue.push(fieldPreview(tok('5'), { canConfirm: true, ttlMs: 600000 }));
          sb.click(btn('开始预检')); await sb.turns(4);
          cmdQueue.push(Object.assign(new Error('预检之后报工记录有变化，请点「重新预检」。'), { status: 409, code: 'stale_write', confirmedUncommitted: true }));
          sb.click(btn('确认导入')); await sb.turns(4);
          assert(!btn('确认导入'), '(c): 确认被拒撤票');
          assert(Boolean(btn('重新预检')) && !btn('开始预检'), '(c): 确认被拒撤票后按钮叫「重新预检」而非「开始预检」');
          assert(shows('上次预检已失效或未通过，请重新预检或更换文件'), '(c): 确认被拒撤票后文件卡副标题切为重检态');

          previewQueue.push(fieldPreview(tok('6'), { canConfirm: true, ttlMs: 30 }));
          sb.click(btn('重新预检')); await sb.turns(4);
          cmdQueue.push(Object.assign(new Error('超时'), { status: 503, code: 'service_unavailable', confirmedUncommitted: false }));
          sb.click(btn('确认导入')); await sb.turns(4);
          nowMs += 40;
          await new Promise(r => setTimeout(r, 50));
          await sb.turns(4);
          assert(!btn('确认导入').disabled, '(c): 结果未知时到期仍可原键重放');
          let finishReload = null;
          reloadImpl = () => new Promise(resolve => { finishReload = resolve; });
          cmdQueue.push({ ok: true, result: 'committed', receipt_ref: tok('r'),
            data: { summary: { total: 1, changed: 1, unchanged: 0 }, machine_permissions_added: [] } });
          sb.click(btn('确认导入')); await sb.turns(4);
          assert.equal(commands.length, 3);
          assert.equal(commands[2].request_key, commands[1].request_key, '(c): 原键重放沿用原 request_key');
          assert(shows('正在刷新现场记录…') && btn('关闭').disabled, '(c): 确收后读回现场记录期间锁住关窗');
          sameJson([imported.length, closed.length], [0, 0], '(c): 读回完成前不交回导入提示也不关窗');
          finishReload(); await sb.turns(4);
          sameJson(imported, [['已导入报工文件（写入 1 行）', []]], '(c): 读回成功后只交回一次导入提示与新增授权');
          assert.equal(closed.length, 1, '(c): 读回成功后自动关窗');
          reloadImpl = async () => {};
          host.unmount();
        }

        // (d) 模板与导出下载 409 不得把首次预检按钮或文件卡副标题误切为重检态，只有当前问题单下载 409 撤票才切换。
        {
          const host = sb.mount(R.createElement(Host));
          pick('首次未预检.xlsx');
          assert(Boolean(btn('开始预检')) && !btn('重新预检'), '(d): 选文件后初始显示开始预检');
          assert(shows('100 字节 · 已选待预检'), '(d): 初选副标题为已选待预检');
          const snap409 = () => Object.assign(new Error('现场记录已变化，请刷新后重试。'), { status: 409, code: 'snapshot_stale', confirmedUncommitted: true });
          // ticket.withFresh 遇 snapshot_stale 会续票重试一次，两次均 409 才会抛到组件 error。
          downloadQueue.push(async () => { throw snap409(); }, async () => { throw snap409(); });
          sb.click(btn('下载模板')); await sb.turns(6);
          assert(shows('现场记录已变化'), '(d): 模板 409 正常显示错误');
          assert(Boolean(btn('开始预检')) && !btn('重新预检'), '(d): 模板下载 409 绝不能把首次预检按钮切为重新预检');
          assert(shows('100 字节 · 已选待预检') && !shows('上次预检已失效或未通过'), '(d): 模板下载 409 绝不能污染初选副标题');
          downloadQueue.push(async () => { throw snap409(); }, async () => { throw snap409(); });
          sb.click(btn('导出当前范围')); await sb.turns(6);
          assert(Boolean(btn('开始预检')) && !btn('重新预检'), '(d): 导出下载 409 绝不能把首次预检按钮切为重新预检');
          assert(shows('100 字节 · 已选待预检') && !shows('上次预检已失效或未通过'), '(d): 导出下载 409 绝不能污染初选副标题');
          host.unmount();
        }

        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True
