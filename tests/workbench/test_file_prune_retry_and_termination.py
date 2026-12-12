"""文件预检窗的剔行重试与保留源终态契约（flow-1 真实后端+真实组件全链路、flow-2 终态与业务变化区分）。"""

import json
import os
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict

from werkzeug.serving import make_server

from tests._support.node_runtime_support import run_node
from tests.workbench.test_workbench_editor_lifecycle_contract import _SANDBOX_PREAMBLE, _run_node
from web import public_token_registry

ROOT = Path(__file__).resolve().parents[2]

_DIAG_HELPERS = r"""
            const findAlert = text => sb.document.find(n => n.attributes.role === 'alert' && n.textContent.includes(text));
            const diagEntries = alert => Object.fromEntries(
              alert.querySelectorAll('dt').map(dt => [dt.textContent, dt.parentNode.childNodes.find(n => n.tagName === 'DD').textContent])
            );
            const assertDiag = (alert, expected, msg) => {
              assert(Boolean(alert), msg + '（缺少对应 role=alert 节点）');
              sameJson(diagEntries(alert), expected, msg);
            };
"""


def _run_node_with_env(script: str, extra_env: Dict[str, str]) -> Dict[str, Any]:
    wrapped = (
        "'use strict';\n"
        "(async () => {\n"
        + script
        + "\n})().catch(err => { console.error(err && err.stack || err); process.exit(1); });"
    )
    env = dict(os.environ)
    env.update(extra_env)
    result = run_node(["-"], input=wrapped, cwd=ROOT, env=env)
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_flow1_prune_lost_response_retries_same_prune_end_to_end(app_client):
    """完整公开链路：首次剔行服务端 200 但响应丢失 → 另一窗口新增启用 MAT-A → 原窗重试剔行并确认 → 公开列表回读 MAT-A 仍启用、MAT-B 已启用。"""
    server = make_server("127.0.0.1", 0, app_client.application)
    port = server.server_port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        report = _run_node_with_env(
            _SANDBOX_PREAMBLE
            + r"""
            const baseUrl = process.env.APS_FLOW_BASE_URL;
            const calls = [];
            const dirtyStates = [];
            let dropNextPrune = true;
            let otherWindowCreated = false;

            const realFetch = globalThis.fetch;
            async function createActiveMatA() {
              const listRes = await realFetch(baseUrl + '/api/workbench/v1/entities/material');
              const listJson = await listRes.json();
              assert.equal(listRes.status, 200);
              const token = listJson.data.create_context.write_token;
              const createRes = await realFetch(baseUrl + '/api/workbench/v1/entities/material/create', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
                body: JSON.stringify({
                  request_key: 'other-win-create-mat-a-00001',
                  write_token: token,
                  input: { business_code: 'MAT-A', label: 'A料', fields: { status: 'active' } }
                })
              });
              assert.equal(createRes.status, 200);
              otherWindowCreated = true;
            }

            const wrappedFetch = async (input, init = {}) => {
              const target = typeof input === 'string' ? input : input.url;
              const pathname = new URL(target).pathname;
              calls.push(pathname);
              const response = await realFetch(target, init);
              if (pathname.endsWith('/imports/material/preview-prune') && dropNextPrune) {
                assert.equal(response.status, 200, '服务端首次剔行应返回 200');
                dropNextPrune = false;
                throw new TypeError('simulated response drop after server 200');
              }
              return response;
            };

            const sb = createSandbox({});
            const R = sb.ctx.React;
            sb.ctx.fetch = wrappedFetch;
            sb.ctx.FormData = globalThis.FormData;
            sb.ctx.Blob = globalThis.Blob;
            sb.ctx.File = globalThis.File;
            sb.ctx.Uint8Array = globalThis.Uint8Array;
            sb.ctx.crypto = globalThis.crypto;
            sb.ctx.location = { origin: baseUrl, href: baseUrl + '/' };
            sb.ctx.__wbStubs = {
              'ResourceControls.jsx': { Modal: controlsStub(R).Modal },
              'ResourceDetailRelations.jsx': () => null,
              'ResourceMaterialPreview.jsx': () => null,
              'WorkbenchGuards.js': { useDirtyGuard: opts => { dirtyStates.push(opts.dirty); return 'flow1-e2e'; }, confirmLeave: async () => true },
              'WorkbenchFormat.js': { number: String, dateTime: String },
              'WorkbenchTerms.js': {
                download_started: name => '已交给浏览器下载：' + name,
                op_type_categories: {},
                merge_modes: {},
                outcomes: { done: verb => verb + '已完成。' },
              },
            };
            const getMod = sb.load([
              'shared/contract/kit.js', 'shared/network/read-arrival.js', 'shared/network/transport.js',
              'resource-contract.js', 'resource-api.js', 'shared/session/write-basis.js', 'shared/session/subject-lifecycle.js',
              'shared/session/command-session.js', 'shared/session/query.js', 'shared/session/preview-session.js',
              'shared/ui/file-input.js', 'shared/ui/icons.jsx', 'WorkbenchReferences.jsx',
              'ResourceControls.jsx', 'shared/ui/SavedResult.jsx', 'shared/session/useImportFlow.js', 'shared/ui/ImportDialogShell.jsx',
              'ResourceMaterialContract.js', 'ResourceForms.jsx', 'ResourceMaterialActions.jsx',
            ]);
            const { ResourceMaterialActions } = getMod('ResourceMaterialActions.jsx');
            // 宿主（ResourceLive）的写后读结算与剔行/重放链路正交：直挂组件时交空闲态。
            const idleSettlement = { loading: false, done: false, error: null, retry() {}, dismiss: () => true };

            const listInit = await (await realFetch(baseUrl + '/api/workbench/v1/entities/material')).json();
            const btn = text => sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === text);
            const shows = text => sb.document.body.textContent.includes(text);
            const waitFor = async (pred, label) => {
              for (let i = 0; i < 60; i++) {
                if (pred()) return;
                await new Promise(r => setTimeout(r, 20));
              }
              throw new Error('timeout waiting for: ' + label);
            };

            const host = sb.mount(R.createElement(ResourceMaterialActions, {
              mode: 'import',
              request: { snapshot_ref: listInit.meta.snapshot_ref, scope: { size: 20 }, refs: [] },
              settlement: idleSettlement, onClose() {}, onCommitted() {},
            }));
            sb.click(btn('CSV (.csv)'));
            const csvText = '\ufeff物料编号,名称,状态\r\nMAT-A,,停用\r\nMAT-B,铝板,启用\r\n';
            const csvFile = new globalThis.File([csvText], 'materials.csv', { type: 'text/csv' });
            const input = sb.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'file');
            sb.ctx.ReactDOM.flushSync(() => sb.handlers(input).onChange({ target: { files: [csvFile], value: csvFile.name }, currentTarget: input }));

            sb.click(btn('开始预检'));
            await waitFor(() => Boolean(btn('剔除报错行后重新预检')), '首次上传预检完成');

            // 点剔行：服务端返回 200，但客户端响应丢失。
            sb.click(btn('剔除报错行后重新预检'));
            await waitFor(() => !btn('确认导入') && Boolean(btn('重新预检')) && shows('重新预检没有收到结果，旧的预检结果已作废。'), '首次剔行响应丢失后撤下旧预检');
            assert(!shows('改过文件请重新选择文件') && !shows('没改过请确认软件仍在运行后重试'), '保留源剔行断连不再沿用本机文件重试文案');
            assert(!shows('已剔除第 2 行'), '响应丢失尚未成功回包时，不应提前把第 2 行记成已剔除');
            assert.equal(btn('Excel (.xlsx)').disabled, false, '进入保留源空闲态不锁模板格式切换');
            assert.equal(btn('CSV (.csv)').disabled, false, '进入保留源空闲态 CSV 模板格式同样可用');
            assert.equal(dirtyStates.at(-1), true, '释放原 File 后活跃保留源仍须保持离开守卫 dirty=true');
            // 模板下载格式切换与活跃保留源正交独立，绝不能清掉保留源或复活原 File。
            sb.click(btn('Excel (.xlsx)'));
            assert.equal(btn('Excel (.xlsx)').attributes['aria-pressed'], 'true', '保留源空闲态可独立切换模板格式');
            assert(Boolean(btn('重新预检')), '切换模板格式绝不能破坏活跃保留源');

            // 另一窗口此时公开新增启用的 MAT-A。
            await createActiveMatA();
            assert.equal(otherWindowCreated, true);

            // 原窗口按提示点「重新预检」：必须重试同一个 preview-prune，绝不能走回整份上传复活第 2 行。
            sb.click(btn('重新预检'));
            await waitFor(() => Boolean(btn('确认导入')) && !btn('确认导入').disabled, '重试剔行成功并可确认');
            assert(shows('已剔除第 2 行，共 1 行'), '成功回包后才把原行号记为已剔除');

            // 确认导入并等待确收：页脚变「完成」。完成行要等宿主写后读结算落定才出，直挂组件交的是空闲态结算。
            sb.click(btn('确认导入'));
            await waitFor(() => Boolean(btn('完成')), '确认导入完成');

            // 统计请求：整份上传只能发生 1 次，剔行 2 次（首次丢失 + 重试同一来源票）。
            const uploadCalls = calls.filter(p => p.endsWith('/imports/material/preview'));
            const pruneCalls = calls.filter(p => p.endsWith('/imports/material/preview-prune'));
            assert.equal(uploadCalls.length, 1, '绝不走回整份原文件上传，实际 calls=' + JSON.stringify(calls));
            assert.equal(pruneCalls.length, 2, '响应丢失后重试的是同一剔行请求，实际 calls=' + JSON.stringify(calls));

            // 公开列表回读业务数据：MAT-A 仍是启用，MAT-B 已启用。
            const finalList = await (await realFetch(baseUrl + '/api/workbench/v1/entities/material')).json();
            const byCode = Object.fromEntries(finalList.data.entities.map(item => [item.business_code, item]));
            assert.equal(byCode['MAT-A'].status, 'active', '被剔除的 MAT-A 绝不能被停用');
            assert.equal(byCode['MAT-B'].status, 'active', '保留的 MAT-B 应已新增启用');

            host.unmount();

            // 路径 B：已发布剔行预检点「更换文件」直接触发隐藏文件输入；原生取消保持原预检不变；选入新合规单文件一步替换来源并释放旧保留源，绝不重传原文件复活已剔行。
            const callsBeforePathB = calls.length;
            const host2 = sb.mount(R.createElement(ResourceMaterialActions, {
              mode: 'import',
              request: { snapshot_ref: finalList.meta.snapshot_ref, scope: { size: 20 }, refs: [] },
              settlement: idleSettlement, onClose() {}, onCommitted() {},
            }));
            sb.click(btn('CSV (.csv)'));
            const csvText2 = '\ufeff物料编号,名称,状态\r\nMAT-C,,停用\r\nMAT-D,铜板,启用\r\n';
            const csvFile2 = new globalThis.File([csvText2], 'materials2.csv', { type: 'text/csv' });
            const input2 = sb.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'file');
            sb.ctx.ReactDOM.flushSync(() => sb.handlers(input2).onChange({ target: { files: [csvFile2], value: csvFile2.name }, currentTarget: input2 }));
            sb.click(btn('开始预检'));
            await waitFor(() => Boolean(btn('剔除报错行后重新预检')), '路径 B 首次上传预检完成');
            sb.click(btn('剔除报错行后重新预检'));
            await waitFor(() => Boolean(btn('确认导入')) && !btn('确认导入').disabled && Boolean(btn('更换文件')), '路径 B 剔行发布完成');
            const callsAfterPrune = calls.length;
            assert.equal(callsAfterPrune - callsBeforePathB, 2, '路径 B 仅 1 次上传 + 1 次剔行');
            const hiddenInput2 = sb.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'file');
            let pickerClicks2 = 0;
            hiddenInput2.click = () => { pickerClicks2++; };
            sb.click(btn('更换文件'));
            assert.equal(pickerClicks2, 1, '已发布态点「更换文件」直接触发隐藏文件输入');
            // 原生取消（空列表）保持既有保留源与已发布预检完整不变。
            sb.ctx.ReactDOM.flushSync(() => sb.handlers(hiddenInput2).onChange({ target: { files: [], value: '' }, currentTarget: hiddenInput2 }));
            assert(Boolean(btn('确认导入')) && !btn('确认导入').disabled, '原生取消保持已发布剔行预检不变');
            // 选入新合规单文件：一步释放旧保留源并撤下旧预检，进入新文件待预检态，绝不重传原件或发剔行请求。
            const csvFile3 = new globalThis.File(['\ufeff物料编号,名称,状态\r\nMAT-E,铁板,启用\r\n'], 'materials3.csv', { type: 'text/csv' });
            sb.ctx.ReactDOM.flushSync(() => sb.handlers(hiddenInput2).onChange({ target: { files: [csvFile3], value: csvFile3.name }, currentTarget: hiddenInput2 }));
            assert(!btn('确认导入') && Boolean(btn('开始预检')) && shows('materials3.csv'), '选入新合规文件一步替换来源并撤下旧剔行预检');
            assert.equal(btn('Excel (.xlsx)').disabled, false, '更换新文件撤下预检后模板格式切换可用');
            assert.equal(dirtyStates.at(-1), true, '选入新文件后保持离开守卫');
            assert.equal(calls.length, callsAfterPrune, '已发布态更换文件后绝不发出任何原件上传或剔行请求');
            host2.unmount();
            console.log(JSON.stringify({ ok: true }));
            """,
            {"APS_FLOW_BASE_URL": f"http://127.0.0.1:{port}"},
        )
        assert report["ok"] is True
    finally:
        server.shutdown()
        server.server_close()


def test_flow1_unconfirmed_real_prune_409_end_to_end(app_client, monkeypatch):
    """端到端真实 Flask 409：首次 /confirm 真实 200 committed 但客户端丢包进入 unconfirmed → 有效期内发二次剔行但在服务端验票前过期返回真实完整 _PRUNE_EXPIRED 409 → 真实窗口与真实 Feedback 不显示“数据没有改动”或禁用换文件指引 → 点重放按原 request_key 拿回同一 receipt_ref。"""
    real_time = public_token_registry.time.time
    clock_offset = [0.0]
    prune_hits = [0]
    monkeypatch.setattr(public_token_registry, "time", SimpleNamespace(time=lambda: real_time() + clock_offset[0]))

    def wsgi_app(environ, start_response):
        if environ["PATH_INFO"].endswith("/imports/material/preview-prune"):
            prune_hits[0] += 1
            if prune_hits[0] == 2:
                clock_offset[0] += 3600.0
        return app_client.application(environ, start_response)

    server = make_server("127.0.0.1", 0, wsgi_app)
    port = server.server_port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        report = _run_node_with_env(
            _SANDBOX_PREAMBLE
            + r"""
            const baseUrl = process.env.APS_FLOW_BASE_URL;
            const confirmKeys = [], confirmReceipts = [];
            let dropNextConfirm = true;
            let rawPrune409 = null;
            let releaseSecondPrune = null;

            const realFetch = globalThis.fetch;
            const wrappedFetch = async (input, init = {}) => {
              const target = typeof input === 'string' ? input : input.url;
              const pathname = new URL(target).pathname;
              if (pathname.endsWith('/imports/material/confirm')) {
                const payload = JSON.parse(init.body);
                confirmKeys.push(payload.request_key);
                const response = await realFetch(target, init);
                assert.equal(response.status, 200, '真实服务端确认应返回 200');
                const body = await response.clone().json();
                assert.equal(body.result, 'committed', '真实服务端确认应落库 committed');
                confirmReceipts.push(body.receipt_ref);
                if (dropNextConfirm) {
                  dropNextConfirm = false;
                  throw new TypeError('simulated confirm response drop after server 200');
                }
                return response;
              }
              const response = await realFetch(target, init);
              if (pathname.endsWith('/imports/material/preview-prune') && response.status === 409) {
                const body = await response.clone().json();
                rawPrune409 = body.error;
                await new Promise(resolve => { releaseSecondPrune = resolve; });
              }
              return response;
            };

            const sb = createSandbox({});
            const R = sb.ctx.React;
            sb.ctx.fetch = wrappedFetch;
            sb.ctx.FormData = globalThis.FormData;
            sb.ctx.Blob = globalThis.Blob;
            sb.ctx.File = globalThis.File;
            sb.ctx.Uint8Array = globalThis.Uint8Array;
            sb.ctx.crypto = globalThis.crypto;
            sb.ctx.location = { origin: baseUrl, href: baseUrl + '/' };
            sb.ctx.__wbStubs = {
              'ResourceControls.jsx': { Modal: controlsStub(R).Modal },
              'ResourceDetailRelations.jsx': () => null,
              'ResourceMaterialPreview.jsx': () => null,
              'WorkbenchGuards.js': { useDirtyGuard: () => 'flow1-r4-409', confirmLeave: async () => true },
              'WorkbenchFormat.js': { number: String, dateTime: String },
              'WorkbenchTerms.js': {
                download_started: name => '已交给浏览器下载：' + name,
                op_type_categories: {},
                merge_modes: {},
                outcomes: { done: verb => verb + '已完成。' },
              },
            };
            const getMod = sb.load([
              'shared/contract/kit.js', 'shared/network/read-arrival.js', 'shared/network/transport.js',
              'resource-contract.js', 'resource-api.js', 'shared/session/write-basis.js', 'shared/session/subject-lifecycle.js',
              'shared/session/command-session.js', 'shared/session/query.js', 'shared/session/preview-session.js',
              'shared/ui/file-input.js', 'shared/ui/icons.jsx', 'WorkbenchReferences.jsx',
              'ResourceControls.jsx', 'shared/ui/SavedResult.jsx', 'shared/session/useImportFlow.js', 'shared/ui/ImportDialogShell.jsx',
              'ResourceMaterialContract.js', 'ResourceForms.jsx', 'ResourceMaterialActions.jsx',
            ]);
            const { ResourceMaterialActions } = getMod('ResourceMaterialActions.jsx');
            // 宿主（ResourceLive）的写后读结算与剔行/重放链路正交：直挂组件时交空闲态。
            const idleSettlement = { loading: false, done: false, error: null, retry() {}, dismiss: () => true };

            const listInit = await (await realFetch(baseUrl + '/api/workbench/v1/entities/material')).json();
            const btn = text => sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === text);
            const shows = text => sb.document.body.textContent.includes(text);
            """
            + _DIAG_HELPERS
            + r"""
            const waitFor = async (pred, label) => {
              for (let i = 0; i < 60; i++) {
                if (pred()) return;
                await new Promise(r => setTimeout(r, 20));
              }
              throw new Error('timeout waiting for: ' + label);
            };

            let closedCount = 0;
            const importWindow = settlement => R.createElement(ResourceMaterialActions, {
              mode: 'import',
              request: { snapshot_ref: listInit.meta.snapshot_ref, scope: { size: 20 }, refs: [] },
              settlement, onClose() { closedCount++; }, onCommitted() {},
            });
            const host = sb.mount(importWindow(idleSettlement));
            sb.click(btn('CSV (.csv)'));
            const csvText = '\ufeff物料编号,名称,状态\r\nMAT-A,,停用\r\nMAT-B,铝板,启用\r\n';
            const csvFile = new globalThis.File([csvText], 'materials.csv', { type: 'text/csv' });
            const input = sb.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'file');
            sb.ctx.ReactDOM.flushSync(() => sb.handlers(input).onChange({ target: { files: [csvFile], value: csvFile.name }, currentTarget: input }));

            sb.click(btn('开始预检'));
            await waitFor(() => Boolean(btn('剔除报错行后重新预检')), '首次上传预检完成');

            sb.click(btn('剔除报错行后重新预检'));
            await waitFor(() => Boolean(btn('确认导入')) && !btn('确认导入').disabled, '首次剔行发布完成');

            // 首次确认：服务端真实落库 200 committed，但客户端丢回包进入 unconfirmed。
            sb.click(btn('确认导入'));
            await waitFor(() => Boolean(btn('重试核对上次结果')) && !btn('重试核对上次结果').disabled, '确认丢包后进入未决态');
            assert.equal(confirmKeys.length, 1);

            // 公开列表读到 MAT-B=active，证明服务端写入已真实生效。
            const midList = await (await realFetch(baseUrl + '/api/workbench/v1/entities/material')).json();
            const byCode = Object.fromEntries(midList.data.entities.map(item => [item.business_code, item]));
            assert.equal(byCode['MAT-B'].status, 'active', '丢包前服务端已真实落库 MAT-B=active');
            assert.equal(byCode['MAT-A'], undefined, '被剔除的 MAT-A 不应落库');

            // 客户端在有效期内发起第二次剔行，服务端在验票前推进时钟返回真实完整 _PRUNE_EXPIRED 409；
            // 先在交付 409 前核对在途期间不推荐禁用按钮，再放行真实 409。
            sb.click(btn('重新预检'));
            await waitFor(() => typeof releaseSecondPrune === 'function', '二次剔行请求进入在途态');
            assert.equal(btn('重试核对上次结果').disabled, true, '二次剔行在途时重放按钮禁用');
            assert.equal(btn('确认导入').disabled, true, '二次剔行在途时确认导入按钮禁用');
            assert(!shows('点「重试核对上次结果」') && !shows('或原确认按钮'), '二次剔行在途时不指引已禁用的重放或原确认按钮');
            assert(shows('正在重新预检；请勿刷新页面，可点「取消」放弃'), '二次剔行在途时命令反馈仅提示取消或等待预检结束');
            releaseSecondPrune();
            await waitFor(() => !btn('重新预检') && shows('本次预检已过期，报错行没有剔除'), '二次剔行收到真实 409');
            assert.equal(
              rawPrune409.message,
              '预检结果已过期，报错行没有剔除，数据没有改动。请点「更换文件」重新选择文件后预检。',
              '后端真实返回的 409 原文应逐字匹配 _PRUNE_EXPIRED'
            );

            assert(!shows('数据没有改动'), '未决态下绝不能显示“数据没有改动”');
            assert(!shows('请点「更换文件」'), '未决态下绝不能指引点击已禁用的「更换文件」');
            assert(!shows('要找回请点「更换文件」'), '未决态下绝不能残留找回换文件指引');
            assert(!shows('或原确认按钮'), '409 撤下确认导入后不再出现“或原确认按钮”');
            assert(shows('直接点「重试核对上次结果」按原编号核对'), '409 撤下确认导入后命令反馈仅指引可用的重放按钮');
            assert(!shows('操作未完成，请核对后重试。'), '中性映射错误必须作为正式用户文案上屏而非被 WorkbenchError 降级');
            assert(shows('本次预检已过期，报错行没有剔除；上次提交结果尚未确认，请点「重试核对上次结果」或点「取消」放弃。'), '显示未决态 409 中性文案');
            assert(shows('当前保留的预检来源已结束；上次提交结果尚未确认，请先点「重试核对上次结果」或点「取消」放弃'), '显示未决态来源结束说明');
            assertDiag(
              findAlert(rawPrune409.request_ref),
              { '错误编号': rawPrune409.code, '状态码': '409', '结果编号': rawPrune409.request_ref },
              '真实 WorkbenchError 精确保留诊断错误编号、状态码与结果编号'
            );
            assert(Boolean(btn('重试核对上次结果')) && !btn('重试核对上次结果').disabled, '文中所点名的「重试核对上次结果」按钮真实可用');
            assert(Boolean(btn('取消')) && !btn('取消').disabled, '文中所点名的「取消」按钮真实可用');
            assert.equal(btn('更换文件').disabled, true, '未决态下更换文件保持禁用');
            assert.equal(btn('下载模板').disabled, true, '未决态下下载模板保持禁用');
            assert(!btn('确认导入') && !btn('重新预检'), '来源结束后撤下重新预检与确认导入');

            // 点击真实 Feedback 渲染出的「重试核对上次结果」，按原 request_key 拿回同一 receipt_ref。
            sb.click(btn('重试核对上次结果'));
            await waitFor(() => Boolean(btn('完成')), '按原键重放拿到成功回执');
            assert.equal(confirmKeys.length, 2, '点重放只新增 1 次确认请求');
            assert.equal(confirmKeys[1], confirmKeys[0], '重放沿用首次 request_key');
            assert.equal(confirmReceipts[1], confirmReceipts[0], '重放返回与首次一致的 receipt_ref');
            assert(Boolean(btn('完成')), '确认完成后页脚按钮变为完成');
            // 确收后宿主（ResourceLive）按 request.reload 重读当前页面：读回进行中锁住全部关闭入口，点「完成」也不关窗。
            const modalOf = () => sb.document.find(n => n.attributes['data-modal'] !== undefined);
            host.render(importWindow({ loading: true, done: false, error: null, retry() {}, dismiss: () => false }));
            assert(shows('正在刷新当前页面…'), '确收后读回当前页面期间由 SavedResult 说明结算状态');
            assert.equal(modalOf().attributes['data-locked'], 'true', '读回当前页面期间弹窗锁住关闭');
            assert.equal(btn('完成').disabled, true, '读回当前页面期间「完成」锁住');
            sb.click(btn('完成'));
            await waitFor(() => true, '读回中点完成');
            assert.equal(closedCount, 0, '读回当前页面期间点「完成」不关窗');
            // 读回失败：窗口留着回执与「刷新保存结果」，关闭入口解锁，用户关窗交给宿主（经 dismiss 补交）。
            host.render(importWindow({ loading: false, done: false, error: Object.assign(new Error('读取失败'), { code: 'read_failed' }), retry() {}, dismiss: () => true }));
            assert(Boolean(btn('刷新保存结果')), '读回失败给「刷新保存结果」');
            assert.equal(modalOf().attributes['data-locked'], 'false', '读回失败后弹窗解锁');
            sb.click(btn('完成'));
            await waitFor(() => closedCount === 1, '读回失败后点完成关窗');
            host.unmount();
            console.log(JSON.stringify({ ok: true }));
            """,
            {"APS_FLOW_BASE_URL": f"http://127.0.0.1:{port}"},
        )
        assert report["ok"] is True
    finally:
        server.shutdown()
        server.server_close()


def test_flow1_unconfirmed_unreceived_confirm_then_expired_replay_409_end_to_end(app_client, monkeypatch):
    """端到端真实 Flask 409 终拒：首次 /confirm 在到达服务端前断连（未落库 MAT-B）→ 剔行过期结束来源 → 点重放按原 request_key 收到真实 409 stale_write → 公开列表无 MAT-B、页面已撤下预检按钮、错误框指引可用的「更换文件」且不出现“请点「重新预检」”，下载模板在途时自动隐去换文件指引。"""
    real_time = public_token_registry.time.time
    clock_offset = [0.0]
    prune_hits = [0]
    monkeypatch.setattr(public_token_registry, "time", SimpleNamespace(time=lambda: real_time() + clock_offset[0]))

    def wsgi_app(environ, start_response):
        if environ["PATH_INFO"].endswith("/imports/material/preview-prune"):
            prune_hits[0] += 1
            if prune_hits[0] == 2:
                clock_offset[0] += 3600.0
        return app_client.application(environ, start_response)

    server = make_server("127.0.0.1", 0, wsgi_app)
    port = server.server_port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        report = _run_node_with_env(
            _SANDBOX_PREAMBLE
            + r"""
            const baseUrl = process.env.APS_FLOW_BASE_URL;
            const confirmKeys = [];
            let dropBeforeServer = true;
            let rawReplay409 = null;
            let releaseTemplate = null;

            const realFetch = globalThis.fetch;
            const wrappedFetch = async (input, init = {}) => {
              const target = typeof input === 'string' ? input : input.url;
              const pathname = new URL(target).pathname;
              if (pathname.endsWith('/imports/material/confirm')) {
                const payload = JSON.parse(init.body);
                confirmKeys.push(payload.request_key);
                if (dropBeforeServer) {
                  dropBeforeServer = false;
                  throw new TypeError('connection dropped before reaching server');
                }
                const response = await realFetch(target, init);
                assert.equal(response.status, 409, '原键重放应收到真实 409');
                const body = await response.clone().json();
                rawReplay409 = body.error;
                return response;
              }
              if (pathname.endsWith('/templates/material')) {
                const response = await realFetch(target, init);
                await new Promise(resolve => { releaseTemplate = resolve; });
                return response;
              }
              return realFetch(target, init);
            };

            const sb = createSandbox({});
            const R = sb.ctx.React;
            sb.ctx.fetch = wrappedFetch;
            sb.ctx.FormData = globalThis.FormData;
            sb.ctx.Blob = globalThis.Blob;
            sb.ctx.File = globalThis.File;
            sb.ctx.Uint8Array = globalThis.Uint8Array;
            sb.ctx.crypto = globalThis.crypto;
            sb.ctx.location = { origin: baseUrl, href: baseUrl + '/' };
            sb.ctx.URL.createObjectURL = () => 'blob:mock';
            sb.ctx.URL.revokeObjectURL = () => {};
            const origCreateElement = sb.document.createElement;
            sb.document.createElement = tag => {
              const el = origCreateElement(tag);
              if (tag === 'a') {
                el.click = () => {};
                el.remove = () => { if (el.parentNode) el.parentNode.removeChild(el); };
              }
              return el;
            };
            sb.ctx.__wbStubs = {
              'ResourceControls.jsx': { Modal: controlsStub(R).Modal },
              'ResourceDetailRelations.jsx': () => null,
              'ResourceMaterialPreview.jsx': () => null,
              'WorkbenchGuards.js': { useDirtyGuard: () => 'flow1-r6-replay409', confirmLeave: async () => true },
              'WorkbenchFormat.js': { number: String, dateTime: String },
              'WorkbenchTerms.js': {
                download_started: name => '已交给浏览器下载：' + name,
                op_type_categories: {},
                merge_modes: {},
                outcomes: { done: verb => verb + '已完成。' },
              },
            };
            const getMod = sb.load([
              'shared/contract/kit.js', 'shared/network/read-arrival.js', 'shared/network/transport.js',
              'resource-contract.js', 'resource-api.js', 'shared/session/write-basis.js', 'shared/session/subject-lifecycle.js',
              'shared/session/command-session.js', 'shared/session/query.js', 'shared/session/preview-session.js',
              'shared/ui/file-input.js', 'shared/ui/icons.jsx', 'WorkbenchReferences.jsx',
              'ResourceControls.jsx', 'shared/ui/SavedResult.jsx', 'shared/session/useImportFlow.js', 'shared/ui/ImportDialogShell.jsx',
              'ResourceMaterialContract.js', 'ResourceForms.jsx', 'ResourceMaterialActions.jsx',
            ]);
            const { ResourceMaterialActions } = getMod('ResourceMaterialActions.jsx');
            // 宿主（ResourceLive）的写后读结算与剔行/重放链路正交：直挂组件时交空闲态。
            const idleSettlement = { loading: false, done: false, error: null, retry() {}, dismiss: () => true };

            const listInit = await (await realFetch(baseUrl + '/api/workbench/v1/entities/material')).json();
            const btn = text => sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === text);
            const shows = text => sb.document.body.textContent.includes(text);
            """
            + _DIAG_HELPERS
            + r"""
            const nonButtonText = (node = sb.document.body) => node.nodeType === 3
              ? node.nodeValue
              : node.tagName === 'BUTTON' ? '' : node.childNodes.map(nonButtonText).join('');
            const waitFor = async (pred, label) => {
              for (let i = 0; i < 60; i++) {
                if (pred()) return;
                await new Promise(r => setTimeout(r, 20));
              }
              throw new Error('timeout waiting for: ' + label);
            };

            const host = sb.mount(R.createElement(ResourceMaterialActions, {
              mode: 'import',
              request: { snapshot_ref: listInit.meta.snapshot_ref, scope: { size: 20 }, refs: [] },
              settlement: idleSettlement, onClose() {}, onCommitted() {},
            }));
            sb.click(btn('CSV (.csv)'));
            const csvText = '\ufeff物料编号,名称,状态\r\nMAT-A,,停用\r\nMAT-B,铝板,启用\r\n';
            const csvFile = new globalThis.File([csvText], 'materials.csv', { type: 'text/csv' });
            const input = sb.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'file');
            sb.ctx.ReactDOM.flushSync(() => sb.handlers(input).onChange({ target: { files: [csvFile], value: csvFile.name }, currentTarget: input }));

            sb.click(btn('开始预检'));
            await waitFor(() => Boolean(btn('剔除报错行后重新预检')), '首次上传预检完成');
            sb.click(btn('剔除报错行后重新预检'));
            await waitFor(() => Boolean(btn('确认导入')) && !btn('确认导入').disabled, '首次剔行发布完成');

            // 首次确认在到达服务端前断连：服务端未落库，前端进入未决态。
            sb.click(btn('确认导入'));
            await waitFor(() => Boolean(btn('重试核对上次结果')) && !btn('重试核对上次结果').disabled, '确认未到达服务端进入未决态');

            // 二次剔行遇服务端 409 结束来源，撤下重新预检与确认导入。
            sb.click(btn('重新预检'));
            await waitFor(() => !btn('重新预检') && shows('本次预检已过期，报错行没有剔除'), '二次剔行过期结束来源');

            // 按原键重放收到真实 409 stale_write 终拒：保留原诊断，改指引可点的「更换文件」而不出现“请点「重新预检」”。
            sb.click(btn('重试核对上次结果'));
            await waitFor(() => !btn('重试核对上次结果') && Boolean(rawReplay409) && shows('预检结果已过期，数据没有改动。'), '原键重放收到真实 409 终拒');
            assert.equal(confirmKeys.length, 2);
            assert.equal(confirmKeys[1], confirmKeys[0], '重放沿用首次 request_key');
            assert(rawReplay409.message.includes('请点「重新预检」'), '后端原始 409 确实带重新预检指引');

            const finalList = await (await realFetch(baseUrl + '/api/workbench/v1/entities/material')).json();
            assert(!finalList.data.entities.some(item => item.business_code === 'MAT-B'), '首发未到达服务端，公开列表不得有 MAT-B');
            assert(!finalList.data.entities.some(item => item.business_code === 'MAT-A'), '被剔除的 MAT-A 不得落库');
            assert(!btn('开始预检') && !btn('重新预检'), '来源已结束且重放终拒后页面已撤下开始/重新预检');
            assert(Boolean(btn('更换文件')) && !btn('更换文件').disabled, '「更换文件」真实可用');
            const replayAlert = findAlert(rawReplay409.request_ref);
            assertDiag(
              replayAlert,
              { '错误编号': rawReplay409.code, '状态码': '409', '结果编号': rawReplay409.request_ref },
              '真实 WorkbenchError 精确保留原 409 错误编号、状态码与结果编号'
            );
            assert(replayAlert.textContent.includes('预检结果已过期，数据没有改动。请点「更换文件」重新选择文件后预检。'), '错误框指引可点的更换文件');
            assert(!shows('请点「重新预检」'), '整页不得出现已撤下的请点重新预检指引');
            assert(!shows('操作未完成，请核对后重试。'), '映射后的错误保持正式中文文案不降级');

            // 此时点「下载模板」在途期间：错误框与来源摘要均隐去更换文件指引，下载完成后恢复。
            sb.click(btn('下载模板'));
            await waitFor(() => typeof releaseTemplate === 'function', '模板下载进入在途态');
            assert.equal(btn('更换文件').disabled, true, '模板下载在途禁用更换文件');
            assert(!nonButtonText().includes('更换文件'), '模板下载在途期间全文除按钮名外不出现更换文件指引');
            assert(shows('预检结果已过期，数据没有改动。'), '模板下载在途仍保留事实句');
            assertDiag(
              findAlert(rawReplay409.request_ref),
              { '错误编号': rawReplay409.code, '状态码': '409', '结果编号': rawReplay409.request_ref },
              '模板下载在途精确保留三项诊断'
            );
            releaseTemplate();
            await waitFor(() => !btn('更换文件').disabled && shows('请点「更换文件」重新选择文件后预检。'), '模板下载结束后恢复更换文件指引');
            host.unmount();
            console.log(JSON.stringify({ ok: true }));
            """,
            {"APS_FLOW_BASE_URL": f"http://127.0.0.1:{port}"},
        )
        assert report["ok"] is True
    finally:
        server.shutdown()
        server.server_close()


def test_flow1_unconfirmed_natural_expiry_then_replay_409_end_to_end(app_client, monkeypatch):
    """A1-1 端到端真实 Flask 409：首次 /confirm 未达服务端进入未决 → 前端推进时钟使保留源自然到期、服务端时钟同步跨期 → 点「重试核对上次结果」按原 request_key 收到真实 409 → 公开列表无 MAT-B，来源结束且真实 409 三项诊断完整保留，文案指引更换文件。"""
    real_time = public_token_registry.time.time
    clock_offset = [0.0]
    monkeypatch.setattr(public_token_registry, "time", SimpleNamespace(time=lambda: real_time() + clock_offset[0]))

    def wsgi_app(environ, start_response):
        if environ["PATH_INFO"].endswith("/imports/material/confirm"):
            clock_offset[0] += 3600.0
        return app_client.application(environ, start_response)

    server = make_server("127.0.0.1", 0, wsgi_app)
    port = server.server_port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        report = _run_node_with_env(
            _SANDBOX_PREAMBLE
            + r"""
            const baseUrl = process.env.APS_FLOW_BASE_URL;
            const calls = [];
            const confirmKeys = [];
            let dropBeforeServer = true;
            let rawReplay409 = null;

            const realFetch = globalThis.fetch;
            const wrappedFetch = async (input, init = {}) => {
              const target = typeof input === 'string' ? input : input.url;
              const pathname = new URL(target).pathname;
              calls.push(pathname);
              if (pathname.endsWith('/imports/material/confirm')) {
                const payload = JSON.parse(init.body);
                confirmKeys.push(payload.request_key);
                if (dropBeforeServer) {
                  dropBeforeServer = false;
                  throw new TypeError('connection dropped before reaching server');
                }
                const response = await realFetch(target, init);
                assert.equal(response.status, 409, '跨期后原键重放应收到真实 409');
                const body = await response.clone().json();
                rawReplay409 = body.error;
                return response;
              }
              return realFetch(target, init);
            };

            const sb = createSandbox({});
            const R = sb.ctx.React;
            let clockOffsetMs = 0;
            const OrigDate = sb.ctx.Date;
            const realSetTimeout = sb.ctx.setTimeout;
            const realClearTimeout = sb.ctx.clearTimeout;
            let timerSeq = 0;
            const scheduled = new Map();
            sb.ctx.Date = class extends OrigDate {
              constructor(...a) { super(...(a.length ? a : [OrigDate.now() + clockOffsetMs])); }
              static now() { return OrigDate.now() + clockOffsetMs; }
            };
            sb.ctx.setTimeout = (fn, delay = 0) => {
              if (delay > 1000) {
                const id = 'sim-' + (++timerSeq);
                scheduled.set(id, { at: sb.ctx.Date.now() + delay, fn });
                return id;
              }
              return realSetTimeout(fn, delay);
            };
            sb.ctx.clearTimeout = id => {
              if (typeof id === 'string' && id.startsWith('sim-')) { scheduled.delete(id); return; }
              realClearTimeout(id);
            };
            const advanceClock = ms => {
              clockOffsetMs += ms;
              const now = sb.ctx.Date.now();
              for (const [id, entry] of scheduled) {
                if (entry.at <= now) {
                  scheduled.delete(id);
                  sb.ctx.ReactDOM.flushSync(() => entry.fn());
                }
              }
            };
            sb.ctx.fetch = wrappedFetch;
            sb.ctx.FormData = globalThis.FormData;
            sb.ctx.Blob = globalThis.Blob;
            sb.ctx.File = globalThis.File;
            sb.ctx.Uint8Array = globalThis.Uint8Array;
            sb.ctx.crypto = globalThis.crypto;
            sb.ctx.location = { origin: baseUrl, href: baseUrl + '/' };
            sb.ctx.__wbStubs = {
              'ResourceControls.jsx': { Modal: controlsStub(R).Modal },
              'ResourceDetailRelations.jsx': () => null,
              'ResourceMaterialPreview.jsx': () => null,
              'WorkbenchGuards.js': { useDirtyGuard: () => 'flow1-r7-natural-expiry', confirmLeave: async () => true },
              'WorkbenchFormat.js': { number: String, dateTime: String },
              'WorkbenchTerms.js': {
                download_started: name => '已交给浏览器下载：' + name,
                op_type_categories: {},
                merge_modes: {},
                outcomes: { done: verb => verb + '已完成。' },
              },
            };
            const getMod = sb.load([
              'shared/contract/kit.js', 'shared/network/read-arrival.js', 'shared/network/transport.js',
              'resource-contract.js', 'resource-api.js', 'shared/session/write-basis.js', 'shared/session/subject-lifecycle.js',
              'shared/session/command-session.js', 'shared/session/query.js', 'shared/session/preview-session.js',
              'shared/ui/file-input.js', 'shared/ui/icons.jsx', 'WorkbenchReferences.jsx',
              'ResourceControls.jsx', 'shared/ui/SavedResult.jsx', 'shared/session/useImportFlow.js', 'shared/ui/ImportDialogShell.jsx',
              'ResourceMaterialContract.js', 'ResourceForms.jsx', 'ResourceMaterialActions.jsx',
            ]);
            const { ResourceMaterialActions } = getMod('ResourceMaterialActions.jsx');
            // 宿主（ResourceLive）的写后读结算与剔行/重放链路正交：直挂组件时交空闲态。
            const idleSettlement = { loading: false, done: false, error: null, retry() {}, dismiss: () => true };

            const listInit = await (await realFetch(baseUrl + '/api/workbench/v1/entities/material')).json();
            const btn = text => sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === text);
            const shows = text => sb.document.body.textContent.includes(text);
            """
            + _DIAG_HELPERS
            + r"""
            const waitFor = async (pred, label) => {
              for (let i = 0; i < 60; i++) {
                if (pred()) return;
                await new Promise(r => setTimeout(r, 20));
              }
              throw new Error('timeout waiting for: ' + label);
            };

            const host = sb.mount(R.createElement(ResourceMaterialActions, {
              mode: 'import',
              request: { snapshot_ref: listInit.meta.snapshot_ref, scope: { size: 20 }, refs: [] },
              settlement: idleSettlement, onClose() {}, onCommitted() {},
            }));
            sb.click(btn('CSV (.csv)'));
            const csvText = '\ufeff物料编号,名称,状态\r\nMAT-A,,停用\r\nMAT-B,铝板,启用\r\n';
            const csvFile = new globalThis.File([csvText], 'materials.csv', { type: 'text/csv' });
            const input = sb.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'file');
            sb.ctx.ReactDOM.flushSync(() => sb.handlers(input).onChange({ target: { files: [csvFile], value: csvFile.name }, currentTarget: input }));

            sb.click(btn('开始预检'));
            await waitFor(() => Boolean(btn('剔除报错行后重新预检')), '首次上传预检完成');
            sb.click(btn('剔除报错行后重新预检'));
            await waitFor(() => Boolean(btn('确认导入')) && !btn('确认导入').disabled, '首次剔行发布完成');

            // 首次确认未到达服务端即断连进入未决态。
            sb.click(btn('确认导入'));
            await waitFor(() => Boolean(btn('重试核对上次结果')) && !btn('重试核对上次结果').disabled, '确认未到达服务端进入未决态');

            // 未决期间前端推进时钟使保留源自然到期：不结束来源、停用重新预检、继续保留原键重放。
            advanceClock(3600000);
            await waitFor(() => btn('重新预检').disabled, '未决期间保留源自然到期停用重新预检');
            assert(Boolean(btn('重试核对上次结果')) && !btn('重试核对上次结果').disabled, '自然到期后重放按钮仍可用');

            // 直接点「重试核对上次结果」按原 request_key 收到真实 HTTP 409：结束来源且完整保留刚到的真实 409 三项诊断。
            sb.click(btn('重试核对上次结果'));
            await waitFor(() => !btn('重试核对上次结果') && Boolean(rawReplay409) && !btn('重新预检'), '原键重放收到真实 409 并结束来源');
            const uploadCalls = calls.filter(p => p.endsWith('/imports/material/preview'));
            const pruneCalls = calls.filter(p => p.endsWith('/imports/material/preview-prune'));
            assert.equal(uploadCalls.length, 1, '自然到期重放路径只发 1 次整份上传 preview');
            assert.equal(pruneCalls.length, 1, '自然到期重放路径只发 1 次 preview-prune');
            assert.equal(confirmKeys.length, 2);
            assert.equal(confirmKeys[1], confirmKeys[0], '重放沿用首次 request_key');

            const finalList = await (await realFetch(baseUrl + '/api/workbench/v1/entities/material')).json();
            assert(!finalList.data.entities.some(item => item.business_code === 'MAT-B'), '首发未到达服务端，公开列表不得有 MAT-B');
            assert(!finalList.data.entities.some(item => item.business_code === 'MAT-A'), '被剔除的 MAT-A 不得落库');
            assert(!btn('开始预检') && !btn('重新预检') && !btn('确认导入'), '重放终拒后来源已结束并撤下预检与确认按钮');
            assert(Boolean(btn('更换文件')) && !btn('更换文件').disabled, '来源结束后「更换文件」立即可用');
            const replayAlert = findAlert(rawReplay409.request_ref);
            assertDiag(
              replayAlert,
              { '错误编号': rawReplay409.code, '状态码': '409', '结果编号': rawReplay409.request_ref },
              '自然到期后新到的真实 409 必须精确保留错误编号、状态码与结果编号'
            );
            assert(replayAlert.textContent.includes('预检结果已过期，数据没有改动。请点「更换文件」重新选择文件后预检。'), '错误框指引更换文件');
            assert(!shows('保留的内容已失效'), '新到的真实 409 不得被本地到期提示覆写');
            assert(!shows('请点「重新预检」'), '来源已结束不得出现请点重新预检指引');
            host.unmount();
            console.log(JSON.stringify({ ok: true }));
            """,
            {"APS_FLOW_BASE_URL": f"http://127.0.0.1:{port}"},
        )
        assert report["ok"] is True
    finally:
        server.shutdown()
        server.server_close()


_FLOW2_SANDBOX = (
    r"""
        let keySeq = 0, nowMs = Date.parse('2026-12-04T10:00:00Z');
        let confirmLeaveImpl = async () => true;
        const uploads = [], prunes = [], bulkPreviews = [], commands = [], downloads = [], dirtyStates = [];
        const queue = [], cmdQueue = [], downloadQueue = [];
        const take = q => { const next = q.shift(); if (next instanceof Error) throw next; return typeof next === 'function' ? next() : next; };
        const row = (number, errors = [], requires = false) => ({ row: number, business_code: 'SUP-' + number, entity_ref: null, action: 'update',
          result: errors.length ? 'rejected' : 'update', before: null, after: {}, changes: {}, notes: [], reference_fields: [], reference_count: 0,
          requires_confirmation: requires, errors: errors.map(message => ({ row: number, field: 'status', code: 'constraint_conflict', message })) });
        const imported = (token, rows, ttlMs = 600000) => ({ meta: { snapshot_ref: null }, warnings: [], data: {
          preview_ref: token, operation: 'supplier.import', expires_at: new Date(nowMs + ttlMs).toISOString(),
          can_confirm: rows.every(item => !item.errors.length), summary: { rejected: rows.filter(item => item.errors.length).length }, rows,
          write_context: { write_token: token, capabilities: { 'supplier.import': true }, blocked_reasons: [] } } });
        const bulkPreview = (token, ttlMs) => ({ meta: { snapshot_ref: tok('s') }, warnings: [], data: {
          preview_ref: token, operation: 'supplier.bulk_delete', expires_at: new Date(nowMs + ttlMs).toISOString(),
          can_confirm: true, summary: { delete: 1 },
          rows: [{ row: 1, business_code: 'SUP-1', entity_ref: 'e'.repeat(48), action: 'delete', result: 'delete',
            before: { business_code: 'SUP-1', label: '甲厂', status: 'active' }, after: null, changes: {}, notes: [],
            reference_fields: [], reference_count: 0, requires_confirmation: false, errors: [] }],
          write_context: { write_token: token, capabilities: { 'supplier.bulk_delete': true }, blocked_reasons: [] } } });
        const fileApi = {
          list: async () => ({ meta: { snapshot_ref: tok('t') }, warnings: [], data: {} }),
          preview: async (path, body) => {
            if (path.endsWith('/preview-prune')) prunes.push(body.preview_ref);
            else if (path.endsWith('/bulk-preview')) bulkPreviews.push(body);
            else uploads.push(body.get('file').name);
            return take(queue);
          },
          download: async (path, query, signal) => { downloads.push({ path, query, signal }); return take(downloadQueue)(signal); },
          command: async (kind, action, refId, body) => { commands.push(body); return take(cmdQueue); },
        };
        const sb = createSandbox({});
        const R = sb.ctx.React;
        const OrigDate = sb.ctx.Date;
        let timerSeq = 0;
        const timers = new Map();
        sb.ctx.Date = class extends OrigDate { constructor(...a) { super(...(a.length ? a : [nowMs])); } static now() { return nowMs; } };
        sb.ctx.setTimeout = (fn, delay) => {
          const id = ++timerSeq;
          timers.set(id, { at: nowMs + delay, fn });
          return id;
        };
        sb.ctx.clearTimeout = id => { timers.delete(id); };
        const flushTimers = () => {
          while (true) {
            let nextId = null, nextEntry = null;
            for (const [id, entry] of timers.entries()) {
              if (entry.at <= nowMs && (!nextEntry || entry.at < nextEntry.at)) {
                nextId = id;
                nextEntry = entry;
              }
            }
            if (nextId === null) break;
            timers.delete(nextId);
            sb.ctx.ReactDOM.flushSync(() => nextEntry.fn());
          }
        };
        const advanceClock = ms => { nowMs += ms; flushTimers(); };
        const moveClockWithoutTimers = ms => { nowMs += ms; };
        sb.ctx.FormData = class { constructor() { this.fields = new Map(); } append(k, v) { this.fields.set(k, v); } get(k) { return this.fields.get(k); } };
        sb.ctx.__wbStubs = {
          'shared/network/transport.js': { requestKey: p => p + '-' + (++keySeq).toString(16).padStart(48, '0'), types: { csv: 'text/csv', xlsx: 'application/xlsx' }, saveBlob() {} },
          'resource-api.js': { forNamespace: () => fileApi },
          'ResourceControls.jsx': { Modal: controlsStub(R).Modal },
          'ResourceDetailRelations.jsx': () => null,
          'ResourceMaterialPreview.jsx': () => null,
          'WorkbenchGuards.js': { useDirtyGuard: opts => { dirtyStates.push(opts.dirty); return 'flow2'; }, confirmLeave: opts => confirmLeaveImpl(opts) },
          'WorkbenchFormat.js': { number: String, dateTime: String },
          'WorkbenchTerms.js': { download_started: String, op_type_categories: {}, merge_modes: {}, outcomes: { done: verb => verb + '已完成。' } },
        };
        const getMod = sb.load([
          'shared/contract/kit.js', 'resource-contract.js', 'shared/session/write-basis.js', 'shared/session/subject-lifecycle.js',
          'shared/session/command-session.js', 'shared/session/query.js', 'shared/session/preview-session.js',
          'shared/ui/file-input.js', 'shared/ui/icons.jsx', 'WorkbenchReferences.jsx',
          'ResourceControls.jsx', 'shared/ui/SavedResult.jsx', 'shared/session/useImportFlow.js', 'shared/ui/ImportDialogShell.jsx',
          'ResourceMaterialContract.js', 'ResourceFileContract.js', 'ResourceForms.jsx', 'ResourceMaterialActions.jsx',
        ]);
        const { failure } = getMod('shared/contract/kit.js');
        const { ResourceFileActionFlow } = getMod('ResourceMaterialActions.jsx');
        // 宿主（ResourceLive）的写后读结算与剔行/终态链路正交：直挂组件时交空闲态。
        const idleSettlement = { loading: false, done: false, error: null, retry() {}, dismiss: () => true };
        const ResourceFile = getMod('ResourceFileContract.js').default;
        const btn = text => sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === text);
        const ack = () => sb.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'checkbox');
        const shows = text => sb.document.body.textContent.includes(text);
"""
    + _DIAG_HELPERS
    + r"""
        const nonButtonText = (node = sb.document.body) => node.nodeType === 3
          ? node.nodeValue
          : node.tagName === 'BUTTON' ? '' : node.childNodes.map(nonButtonText).join('');
        const netDropped = () => failure('无法连接本机服务，请确认软件仍在运行后刷新页面核对最新状态。');
        const xlsx = name => ({ name, size: 16, slice: () => ({ arrayBuffer: async () => new Uint8Array([80, 75, 3, 4]).buffer }) });
        const csv = name => ({ name, size: 16, slice: () => ({ arrayBuffer: async () => new Uint8Array([0xe7, 0xbc, 0x96, 0xe5]).buffer }) });
        const pick = file => {
          const input = sb.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'file');
          sb.ctx.ReactDOM.flushSync(() => sb.handlers(input).onChange({ target: { files: [file], value: file.name }, currentTarget: input }));
        };
        const openSupplier = () => sb.mount(R.createElement(ResourceFileActionFlow, {
          mode: 'import', request: { snapshot_ref: tok('s'), scope: { size: 20 }, refs: [] },
          contract: ResourceFile.create('supplier'), settlement: idleSettlement, onClose() {}, onCommitted() {},
        }));
        const openSupplierBulk = () => sb.mount(R.createElement(ResourceFileActionFlow, {
          mode: 'bulk', request: { snapshot_ref: tok('s'), scope: { size: 20 }, refs: [ref(1)] },
          contract: ResourceFile.create('supplier'), settlement: idleSettlement, onClose() {}, onCommitted() {},
        }));
"""
)


def test_flow2_retained_source_termination_and_stale_write_distinction():
    """flow-2：剩零行 422、保留源过期 409、保留源自然到期均结束来源（只留更换文件）；确认业务变化 409 stale_write 仍可按保留源重新预检；结果未知保留原键重放。"""
    report = _run_node(
        _SANDBOX_PREAMBLE
        + _FLOW2_SANDBOX
        + r"""

        // (a) 保留源再次剔行直接复用 job，随后剔后剩零行 422：撤票、撤勾选、撤「重新预检」，只留「更换文件」；模板下载在途期间隐去换文件指引并保留诊断。
        {
          const host = openSupplier();
          pick(xlsx('供应商A.xlsx'));
          queue.push(imported(tok('1'), [row(2, ['编号重复']), row(3, [], true), row(4, [], true)]));
          sb.click(btn('开始预检')); await sb.turns(4);
          queue.push(imported(tok('2'), [row(3, ['供应商已停用']), row(4, [], true)]));
          sb.click(btn('剔除报错行后重新预检')); await sb.turns(4);
          queue.push(imported(tok('3'), [row(4, [], true)]));
          sb.click(btn('剔除报错行后重新预检')); await sb.turns(4);
          sameJson(prunes, [tok('1'), tok('2')], '(a): 保留源再次点击剔行按钮直接复用已保存 job');
          assert(shows('已剔除第 2、3 行，共 2 行'), '(a): 保留源二次剔行累计记录原行号');
          sb.change(ack(), '', true);
          queue.push(imported(tok('4'), [row(4, ['至少保留一家可用供应商'])]));
          sb.click(btn('重新预检')); await sb.turns(4);
          const ref422 = 'a1'.repeat(16);
          queue.push(failure('去掉报错的行以后没有可保留的有效行，数据没有改动。请改好文件后点「更换文件」重新选择。',
            { status: 422, code: 'invalid_input', requestRef: ref422, confirmedUncommitted: true }));
          sb.click(btn('重新预检')); await sb.turns(4);
          assert(!btn('确认导入') && !ack(), '(a): 422 剩零行撤下旧票与勾选');
          assert(!btn('重新预检') && !btn('开始预检'), '(a): 422 剩零行撤下「重新预检」，不能再发死票也不能退回整份上传');
          assert(Boolean(btn('更换文件')), '(a): 422 剩零行只留「更换文件」');
          assert(shows('去掉报错的行以后没有可保留的有效行，数据没有改动。请改好文件后点「更换文件」重新选择。'), '(a): 显示 422 终态提示');
          let resolve422Template = null;
          downloadQueue.push(() => () => new Promise(res => { resolve422Template = res; }));
          sb.click(btn('下载模板')); await sb.turns(2);
          assert.equal(btn('更换文件').disabled, true, '(a): 422 后下载模板在途禁用更换文件');
          assert(!nonButtonText().includes('更换文件'), '(a): 422 后下载模板在途全文（除按钮名外）不出现更换文件指令');
          const alert422 = findAlert(ref422);
          assertDiag(
            alert422,
            { '错误编号': 'invalid_input', '状态码': '422', '结果编号': ref422 },
            '(a): 422 后下载模板在途精确保留错误编号、状态码与结果编号'
          );
          assert(
            alert422.textContent.includes('去掉报错的行以后没有可保留的有效行，数据没有改动。') && !shows('操作未完成，请核对后重试。'),
            '(a): 422 后下载模板在途保留事实句且不降级'
          );
          resolve422Template({ filename: '供应商导入模板.xlsx', contentType: 'application/xlsx', blob: {} });
          await sb.turns(4);
          assert(shows('请改好文件后点「更换文件」重新选择。'), '(a): 422 模板下载完成后恢复换文件指引');
          const hiddenInput422 = sb.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'file');
          let pickerClicks422 = 0;
          hiddenInput422.click = () => { pickerClicks422++; };
          sb.click(btn('更换文件'));
          assert.equal(pickerClicks422, 1, '(a): 点更换文件直接触发隐藏文件输入');
          pick(xlsx('供应商A-修正.xlsx'));
          assert(Boolean(btn('开始预检')) && shows('供应商A-修正.xlsx'), '(a): 选入新合规文件一步替换来源并恢复开始预检');
          host.unmount();
        }

        // (b) 保留源过期 409：撤票、撤勾选、撤「重新预检」，只留「更换文件」；模板下载在途期间隐去换文件指引并保留诊断。
        {
          const host = openSupplier();
          pick(xlsx('供应商B.xlsx'));
          queue.push(imported(tok('a'), [row(2, ['编号重复']), row(3, [], true)]));
          sb.click(btn('开始预检')); await sb.turns(4);
          queue.push(imported(tok('b'), [row(3, [], true)]));
          sb.click(btn('剔除报错行后重新预检')); await sb.turns(4);
          const ref409 = 'a2'.repeat(16);
          queue.push(failure('预检结果已过期，报错行没有剔除，数据没有改动。请点「更换文件」重新选择文件后预检。',
            { status: 409, code: 'snapshot_stale', requestRef: ref409, confirmedUncommitted: true }));
          sb.click(btn('重新预检')); await sb.turns(4);
          assert(!btn('确认导入') && !ack() && !btn('重新预检') && !btn('开始预检'), '(b): 保留源 409 结束来源');
          assert(Boolean(btn('更换文件')), '(b): 保留源 409 只留更换文件');
          let resolve409Template = null;
          downloadQueue.push(() => () => new Promise(res => { resolve409Template = res; }));
          sb.click(btn('下载模板')); await sb.turns(2);
          assert.equal(btn('更换文件').disabled, true, '(b): 409 后下载模板在途禁用更换文件');
          assert(!nonButtonText().includes('更换文件'), '(b): 409 后下载模板在途全文（除按钮名外）不出现更换文件指令');
          const alert409 = findAlert(ref409);
          assertDiag(
            alert409,
            { '错误编号': 'snapshot_stale', '状态码': '409', '结果编号': ref409 },
            '(b): 409 后下载模板在途精确保留错误编号、状态码与结果编号'
          );
          assert(
            alert409.textContent.includes('预检结果已过期，报错行没有剔除，数据没有改动。') && !shows('操作未完成，请核对后重试。'),
            '(b): 409 后下载模板在途保留事实句且不降级'
          );
          resolve409Template({ filename: '供应商导入模板.xlsx', contentType: 'application/xlsx', blob: {} });
          await sb.turns(4);
          assert(shows('请点「更换文件」重新选择文件后预检。'), '(b): 409 模板下载完成后恢复换文件指引');
          host.unmount();
        }

        // (c) 保留源自然到期：立即结束来源只留「更换文件」；但确认结果未知（unconfirmed）时到期保留原键重放。
        {
          const host = openSupplier();
          pick(xlsx('供应商C.xlsx'));
          queue.push(imported(tok('c'), [row(2, ['错']), row(3, [], true)], 50));
          sb.click(btn('开始预检')); await sb.turns(4);
          queue.push(imported(tok('d'), [row(3, [], true)], 30));
          sb.click(btn('剔除报错行后重新预检')); await sb.turns(4);
          sb.change(ack(), '', true);
          advanceClock(40);
          await sb.turns(4);
          assert(!btn('确认导入') && !ack() && !btn('重新预检') && !btn('开始预检'), '(c): 保留源自然到期自动撤票与重试入口');
          assert(Boolean(btn('更换文件')), '(c): 保留源自然到期只留更换文件');
          host.unmount();

          const host2 = openSupplier();
          pick(xlsx('供应商C2.xlsx'));
          queue.push(imported(tok('e'), [row(2, ['错']), row(3)], 60000));
          sb.click(btn('开始预检')); await sb.turns(4);
          queue.push(imported(tok('f'), [row(3)], 30));
          sb.click(btn('剔除报错行后重新预检')); await sb.turns(4);
          cmdQueue.push(failure('结果未知', { status: 503, code: 'service_unavailable' }));
          sb.click(btn('确认导入')); await sb.turns(4);
          advanceClock(50);
          await sb.turns(4);
          assert(Boolean(btn('确认导入')) && !btn('确认导入').disabled, '(c2): 结果未知时到期不撤票、仍可原键重放');
          cmdQueue.push({ ok: true, result: 'committed', receipt_ref: tok('r'), data: { summary: { updated: 1 } } });
          sb.click(btn('确认导入')); await sb.turns(4);
          assert.equal(commands.length, 2);
          assert.equal(commands[1].request_key, commands[0].request_key, '(c2): 原键重放成功');
          host2.unmount();
        }

        // (d) 确认因业务变化被 409 stale_write 拒绝 ≠ 保留源消失：撤票但保留「重新预检」，重检走保留源不重传整份原文件。
        {
          uploads.length = 0; prunes.length = 0;
          const host = openSupplier();
          pick(xlsx('供应商D.xlsx'));
          queue.push(imported(tok('g'), [row(2, ['错']), row(3)]));
          sb.click(btn('开始预检')); await sb.turns(4);
          queue.push(imported(tok('h'), [row(3)]));
          sb.click(btn('剔除报错行后重新预检')); await sb.turns(4);
          cmdQueue.push(failure('预检之后资料已变化，请重新预检。', { status: 409, code: 'stale_write', confirmedUncommitted: true }));
          sb.click(btn('确认导入')); await sb.turns(4);
          assert(!btn('确认导入'), '(d): 确认被 stale_write 拒绝后撤下旧票');
          assert(Boolean(btn('重新预检')), '(d): 业务变化失效保留「重新预检」，不要求一律换文件');
          queue.push(imported(tok('i'), [row(3)]));
          sb.click(btn('重新预检')); await sb.turns(4);
          sameJson(uploads, ['供应商D.xlsx'], '(d): 重检不重传整份原文件');
          sameJson(prunes, [tok('g'), tok('h')], '(d): 重检继续按保留源票 h 重跑');
          assert(Boolean(btn('确认导入')) && !btn('确认导入').disabled, '(d): 重新预检成功发布新票 i');
          host.unmount();
        }

        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True


def test_flow2_retained_source_independent_expiry_and_inflight_cross_deadline():
    """撤下 data（断连或 409 stale_write）后保留源仍按自身 expires_at 独立到期；跨期限在途剔行成功采用新票清旧错、失败按期限结束；发送前复核期限。"""
    report = _run_node(
        _SANDBOX_PREAMBLE
        + _FLOW2_SANDBOX
        + r"""

        // (a) 首次剔行断连撤下 data 后，错误框使用保留源重试文案（不含本机文件提示），保留源仍按原票 expires_at 独立到期结束，并清掉旧断连提示。
        {
          const host = openSupplier();
          pick(xlsx('断连到期.xlsx'));
          queue.push(imported(tok('1'), [row(2, ['错']), row(3)], 30));
          sb.click(btn('开始预检')); await sb.turns(4);
          queue.push(netDropped());
          sb.click(btn('剔除报错行后重新预检')); await sb.turns(4);
          assert(!btn('确认导入') && Boolean(btn('重新预检')), '(a): 断连后 data 已撤、保留源仍可重试');
          assert(shows('重新预检没有收到结果，旧的预检结果已作废。请确认软件仍在运行后点「重新预检」重试，或点「更换文件」重新选择。'), '(a): 保留源有效期内断连展示保留源重试文案');
          assert(!shows('改过文件请重新选择文件') && !shows('没改过请确认软件仍在运行后重试'), '(a): 保留源断连不沿用本机文件文案');
          assert.equal(btn('Excel (.xlsx)').disabled, false, '(a): 保留源空闲态模板格式切换正交独立');
          sb.click(btn('CSV (.csv)'));
          assert(Boolean(btn('重新预检')), '(a): 切换模板格式不破坏活跃保留源');
          assert.equal(dirtyStates.at(-1), true, '(a): 断连态活跃保留源保持离开守卫');
          advanceClock(40);
          await sb.turns(4);
          assert(!btn('重新预检') && !btn('开始预检') && Boolean(btn('更换文件')), '(a): data 已撤时保留源仍按自身期限到期结束');
          assert.equal(btn('Excel (.xlsx)').disabled, false, '(a): 来源结束空闲态模板格式切换正交独立');
          assert(shows('保留的内容已失效'), '(a): 显示保留源到期提示');
          assert(!shows('重新预检没有收到结果'), '(a): 进入终态清掉旧断连提示');
          assert.equal(dirtyStates.at(-1), false, '(a): 来源结束后离开守卫复位');
          host.unmount();
        }

        // (b) 确认被 409 stale_write 撤下 data 后，保留源仍按自身 expires_at 独立到期结束，并清掉旧确认拒绝及其诊断。
        {
          const host = openSupplier();
          pick(xlsx('确认撤票到期.xlsx'));
          queue.push(imported(tok('2'), [row(2, ['错']), row(3)], 60000));
          sb.click(btn('开始预检')); await sb.turns(4);
          queue.push(imported(tok('3'), [row(3)], 30));
          sb.click(btn('剔除报错行后重新预检')); await sb.turns(4);
          const refStaleOld = 'b1'.repeat(16);
          cmdQueue.push(failure('预检之后资料已变化，请重新预检。', { status: 409, code: 'stale_write', requestRef: refStaleOld, confirmedUncommitted: true }));
          sb.click(btn('确认导入')); await sb.turns(4);
          assert(!btn('确认导入') && Boolean(btn('重新预检')), '(b): stale_write 撤票后保留源仍在有效期内');
          assertDiag(
            findAlert(refStaleOld),
            { '错误编号': 'stale_write', '状态码': '409', '结果编号': refStaleOld },
            '(b): 到期前先显示旧确认拒绝的三项诊断'
          );
          assert.equal(dirtyStates.at(-1), true, '(b): stale_write 后活跃保留源保持离开守卫');
          advanceClock(40);
          await sb.turns(4);
          assert(!btn('重新预检') && Boolean(btn('更换文件')), '(b): stale_write 撤下 data 后保留源仍按自身期限到期结束');
          assert(shows('保留的内容已失效'), '(b): 显示保留源到期提示');
          assert(!shows('预检之后资料已变化') && findAlert(refStaleOld) === null, '(b): 进入终态清掉旧确认拒绝反馈及其诊断');
          host.unmount();
        }

        // (c) 旧期限前发出剔行请求，在途跨过旧期限后成功回包：采用新票与新期限，清掉旧票错误，绝不同时显示「确认导入」与「保留的内容已失效」。
        {
          const host = openSupplier();
          pick(xlsx('跨期限成功.xlsx'));
          queue.push(imported(tok('4'), [row(2, ['错']), row(3)], 60000));
          sb.click(btn('开始预检')); await sb.turns(4);
          queue.push(imported(tok('5'), [row(3)], 30));
          sb.click(btn('剔除报错行后重新预检')); await sb.turns(4);
          let resolvePrune = null;
          queue.push(() => new Promise(r => { resolvePrune = r; }));
          sb.click(btn('重新预检')); await sb.turns(2);
          advanceClock(40);
          await sb.turns(4);
          resolvePrune(imported(tok('6'), [row(3)], 600000));
          await sb.turns(4);
          assert(Boolean(btn('确认导入')) && !btn('确认导入').disabled, '(c): 跨期限成功回包发布有效新票');
          assert(!shows('保留的内容已失效') && !shows('预检结果已过期'), '(c): 成功采用新票后不能残留旧票到期提示');
          host.unmount();
        }

        // (d) 旧期限前发出剔行请求，在途跨过旧期限后失败（500）：按当前期限结束来源，同时保留该次 500 错误与诊断信息，不谎称没有重新预检。
        {
          const host = openSupplier();
          pick(xlsx('跨期限失败.xlsx'));
          queue.push(imported(tok('7'), [row(2, ['错']), row(3)], 60000));
          sb.click(btn('开始预检')); await sb.turns(4);
          queue.push(imported(tok('8'), [row(3)], 30));
          sb.click(btn('剔除报错行后重新预检')); await sb.turns(4);
          let rejectPrune = null;
          queue.push(() => new Promise((_r, rej) => { rejectPrune = rej; }));
          sb.click(btn('重新预检')); await sb.turns(2);
          advanceClock(40);
          await sb.turns(4);
          const refCross500 = 'a3'.repeat(16);
          rejectPrune(failure('服务暂不可用', { status: 500, code: 'service_unavailable', requestRef: refCross500 }));
          await sb.turns(4);
          assert(!btn('重新预检') && Boolean(btn('更换文件')), '(d): 跨期限失败按当前期限结束来源');
          assert(shows('当前保留的预检来源已结束，请点「更换文件」重新选择文件'), '(d): 来源摘要显示已结束并指引更换文件');
          assert(shows('服务暂不可用') && !shows('没有重新预检') && !shows('操作未完成，请核对后重试。'), '(d): 保留已发请求的 500 错误且不声称没有重新预检');
          assertDiag(
            findAlert(refCross500),
            { '错误编号': 'service_unavailable', '状态码': '500', '结果编号': refCross500 },
            '(d): 正常态跨期 500 精确保留错误编号、状态码与结果编号'
          );
          host.unmount();
        }

        // (d2) 普通态剔行在有效期内发出、跨期遭遇网络断连结束来源：展示保留源已过期与换文件指引，绝不沿用本机文件重试文案。
        {
          const host = openSupplier();
          pick(xlsx('跨期断连.xlsx'));
          queue.push(imported(tok('x'), [row(2, ['错']), row(3)], 60000));
          sb.click(btn('开始预检')); await sb.turns(4);
          queue.push(imported(tok('y'), [row(3)], 30));
          sb.click(btn('剔除报错行后重新预检')); await sb.turns(4);
          let rejectDropout = null;
          queue.push(() => new Promise((_r, rej) => { rejectDropout = rej; }));
          sb.click(btn('重新预检')); await sb.turns(2);
          advanceClock(40);
          await sb.turns(4);
          rejectDropout(netDropped());
          await sb.turns(4);
          assert(!btn('重新预检') && !btn('开始预检') && Boolean(btn('更换文件')) && !btn('更换文件').disabled, '(d2): 跨期断连结束来源并只留可用更换文件');
          assert(shows('本次重新预检没有收到结果，保留的预检来源已过期。请点「更换文件」重新选择文件后预检。'), '(d2): 错误框展示保留源已过期与换文件指引');
          assert(
            !shows('没改过请确认软件仍在运行后重试') && !shows('改过文件请重新选择文件') && !shows('点「重新预检」') && !shows('操作未完成，请核对后重试。'),
            '(d2): 跨期断连绝不出现本机文件重试文案或已撤重新预检指引'
          );
          let resolveDropTemplate = null;
          downloadQueue.push(() => () => new Promise(res => { resolveDropTemplate = res; }));
          sb.click(btn('下载模板')); await sb.turns(2);
          assert(!nonButtonText().includes('更换文件'), '(d2): 跨期断连后模板下载在途隐去更换文件指引');
          assert(shows('本次重新预检没有收到结果，保留的预检来源已过期。'), '(d2): 跨期断连后模板下载在途保留过期事实句');
          resolveDropTemplate({ filename: '供应商导入模板.xlsx', contentType: 'application/xlsx', blob: {} });
          await sb.turns(4);
          assert(shows('本次重新预检没有收到结果，保留的预检来源已过期。请点「更换文件」重新选择文件后预检。'), '(d2): 模板下载结束后恢复换文件指引');
          host.unmount();
        }

        // (e) 发送前复核期限：时钟已过期限但定时器尚未触发时点「重新预检」，直接阻止新请求并结束来源。
        {
          prunes.length = 0;
          const host = openSupplier();
          pick(xlsx('发送前复核.xlsx'));
          queue.push(imported(tok('9'), [row(2, ['错']), row(3)], 60000));
          sb.click(btn('开始预检')); await sb.turns(4);
          queue.push(imported(tok('a'), [row(3)], 60000));
          sb.click(btn('剔除报错行后重新预检')); await sb.turns(4);
          assert.equal(prunes.length, 1);
          moveClockWithoutTimers(60001);
          sb.click(btn('重新预检')); await sb.turns(4);
          assert.equal(prunes.length, 1, '(e): 超过期限后发送前拦截，绝不发出新剔行请求');
          assert(!btn('重新预检') && Boolean(btn('更换文件')), '(e): 拦截后直接进入终态只留更换文件');
          host.unmount();
        }

        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True


def test_flow2_unconfirmed_guard_cross_expiry_and_template_download_abort():
    """A1 真实交错回归：未决确认离开守卫期间跨过保留源期限拦停并保留重放；未决确认下服务端 409 不指引禁用更换文件；本机文件剔行跨期保原件；在途模板下载随保留源到期中止且晚到失败不污染新会话。"""
    report = _run_node(
        _SANDBOX_PREAMBLE
        + _FLOW2_SANDBOX
        + r"""

        // (a) 未决确认（command.unconfirmed）下点「重新预检」弹离开确认框，等待确认期间跨过保留源 expiresAt 后点继续：
        // 绝不发出新剔行或上传请求、提示先点「重试核对上次结果」而不指引禁用的「更换文件」、点重放仍按原 request_key 拿回成功回执。
        {
          const host = openSupplier();
          pick(xlsx('未决跨期.xlsx'));
          queue.push(imported(tok('1'), [row(2, ['错']), row(3)], 60000));
          sb.click(btn('开始预检')); await sb.turns(4);
          queue.push(imported(tok('2'), [row(3)], 60000));
          sb.click(btn('剔除报错行后重新预检')); await sb.turns(4);
          cmdQueue.push(failure('结果未知', { status: 503, code: 'service_unavailable' }));
          sb.click(btn('确认导入')); await sb.turns(4);
          assert.equal(uploads.length, 1);
          assert.equal(prunes.length, 1);
          assert.equal(commands.length, 1);
          assert(Boolean(btn('重试核对上次结果')) && btn('更换文件').disabled, '(a): 未决确认下锁住更换文件并给重放入口');

          let resolveLeave = null;
          confirmLeaveImpl = () => new Promise(resolve => { resolveLeave = resolve; });
          sb.click(btn('重新预检')); await sb.turns(2);
          assert(typeof resolveLeave === 'function', '(a): 未决确认下点重新预检必须先等待离开确认');

          moveClockWithoutTimers(60001);
          resolveLeave(true);
          await sb.turns(6);
          confirmLeaveImpl = async () => true;

          assert.equal(prunes.length, 1, '(a): 等待确认期间跨期后绝不发出过期剔行请求');
          assert.equal(uploads.length, 1, '(a): 绝不退回整份原文件上传');
          assert(shows('已剔除第 2 行，共 1 行'), '(a): 已发布横幅保留累计剔行事实');
          assert(shows('当前保留的预检来源已过期，没有重新预检。请先点「重试核对上次结果」核对上次提交结果，或点「取消」放弃未确认提交。'), '(a): 显示先核对上次提交结果的清晰提示');
          assert(!shows('数据没有改动'), '(a): 不声称数据没有改动');
          assert(!shows('请点「更换文件」'), '(a): 不指引点击此时禁用的更换文件');
          assert(!shows('要找回请点「更换文件」'), '(a): 已发布横幅不拼接已禁用的更换文件指引');
          assert(Boolean(btn('重试核对上次结果')) && !btn('重试核对上次结果').disabled, '(a): 点名的重放按钮真实可用');
          assert(Boolean(btn('取消')) && !btn('取消').disabled, '(a): 点名的取消按钮真实可用');
          assert.equal(btn('更换文件').disabled, true, '(a): 更换文件仍保持禁用');
          assert.equal(btn('重新预检').disabled, true, '(a): 到期后停用重新预检');

          cmdQueue.push({ ok: true, result: 'committed', receipt_ref: tok('r'), data: { summary: { updated: 1 } } });
          sb.click(btn('重试核对上次结果')); await sb.turns(4);
          assert.equal(commands.length, 2, '(a): 重放发出第二次同一意图请求');
          assert.equal(commands[1].request_key, commands[0].request_key, '(a): 重放沿用原始 request_key');
          assert(Boolean(btn('完成')), '(a): 按原键重放拿回成功回执');
          host.unmount();
        }

        // (b) 期限内合法发出剔行请求后服务端返回完整 _PRUNE_EXPIRED 409 且仍处于 command.unconfirmed：
        // 真实 Feedback 下不显示“数据没有改动”或禁用换文件指令，只指引可用重放或取消，并保留诊断字段。
        {
          prunes.length = 0; commands.length = 0;
          const host = openSupplier();
          pick(xlsx('未决409.xlsx'));
          queue.push(imported(tok('3'), [row(2, ['错']), row(3)], 60000));
          sb.click(btn('开始预检')); await sb.turns(4);
          queue.push(imported(tok('4'), [row(3)], 60000));
          sb.click(btn('剔除报错行后重新预检')); await sb.turns(4);
          cmdQueue.push(failure('结果未知', { status: 503, code: 'service_unavailable' }));
          sb.click(btn('确认导入')); await sb.turns(4);
          const refUnconf409 = 'a4'.repeat(16);
          queue.push(failure('预检结果已过期，报错行没有剔除，数据没有改动。请点「更换文件」重新选择文件后预检。',
            { status: 409, code: 'snapshot_stale', requestRef: refUnconf409, confirmedUncommitted: true }));
          sb.click(btn('重新预检')); await sb.turns(4);

          assert.equal(prunes.length, 2, '(b): 期限内合法发出剔行请求');
          assert(shows('本次预检已过期，报错行没有剔除；上次提交结果尚未确认，请点「重试核对上次结果」或点「取消」放弃。'), '(b): 映射为未决态 409 中性文案');
          assert(shows('当前保留的预检来源已结束；上次提交结果尚未确认，请先点「重试核对上次结果」或点「取消」放弃'), '(b): 来源结束且有未决提交时指引重放或取消放弃');
          assert(!shows('数据没有改动'), '(b): 未决态下绝不声称数据没有改动');
          assert(!shows('请点「更换文件」'), '(b): 不指引此时禁用的更换文件');
          assert(!shows('要找回请点「更换文件」'), '(b): 不残留找回换文件指引');
          assertDiag(
            findAlert(refUnconf409),
            { '错误编号': 'snapshot_stale', '状态码': '409', '结果编号': refUnconf409 },
            '(b): 精确保留原 409 的错误编号、状态码与结果编号'
          );
          assert(!shows('操作未完成，请核对后重试。'), '(b): 映射文案不降级');
          assert(Boolean(btn('重试核对上次结果')) && !btn('重试核对上次结果').disabled, '(b): 点名的重放按钮真实可用');
          assert(Boolean(btn('取消')) && !btn('取消').disabled, '(b): 点名的取消按钮真实可用');
          assert.equal(btn('更换文件').disabled, true, '(b): 更换文件保持禁用');
          assert.equal(btn('下载模板').disabled, true, '(b): 下载模板保持禁用');
          cmdQueue.push({ ok: true, result: 'committed', receipt_ref: tok('s'), data: { summary: { updated: 1 } } });
          sb.click(btn('重试核对上次结果')); await sb.turns(4);
          assert.equal(commands.length, 2);
          assert.equal(commands[1].request_key, commands[0].request_key, '(b): 409 后仍按原键重放成功');
          assert(Boolean(btn('完成')), '(b): 409 结束来源后原键重放拿到成功回执');
          host.unmount();
        }

        // (c) 首次剔行前跨过原预检期限（本机 File 仍在）：不发剔行请求、不释放本机 File，撤下旧预检并允许点「重新预检」重新核对。
        {
          uploads.length = 0; prunes.length = 0;
          const host = openSupplier();
          pick(xlsx('本机跨期.xlsx'));
          queue.push(imported(tok('5'), [row(2, ['错']), row(3)], 60000));
          sb.click(btn('开始预检')); await sb.turns(4);
          moveClockWithoutTimers(60001);
          sb.click(btn('剔除报错行后重新预检')); await sb.turns(4);
          assert.equal(prunes.length, 0, '(c): 首次剔行已跨期时不发出剔行请求');
          assert.equal(uploads.length, 1, '(c): 此时尚未重传');
          assert(shows('预检结果已过期，没有剔除报错行。原文件仍在，请点「重新预检」重新核对。'), '(c): 提示原文件仍在可重新预检');
          assert(!btn('确认导入') && Boolean(btn('重新预检')) && !btn('重新预检').disabled, '(c): 撤下旧预检并给出可用的重新预检按钮');
          queue.push(imported(tok('6'), [row(3)], 60000));
          sb.click(btn('重新预检')); await sb.turns(4);
          sameJson(uploads, ['本机跨期.xlsx', '本机跨期.xlsx'], '(c): 原 File 未被释放，可直接重新预检');
          assert(Boolean(btn('确认导入')) && !btn('确认导入').disabled, '(c): 重新预检成功后可确认导入');
          host.unmount();

          // (c2) 含报错行的本机文件预检自然到期后点「重新预检」：到期态真实 Button 渲染 .wb-reason；重检在途（activeRead）期间整页（含 .wb-reason）绝不出现“请重新预检”与“请修正后重新预检”。
          const hostExpired = openSupplier();
          pick(xlsx('本机报错到期.xlsx'));
          queue.push(imported(tok('e'), [row(2, ['错']), row(3)], 30));
          sb.click(btn('开始预检')); await sb.turns(4);
          assert(shows('可以下载问题清单对照修改，也可以去掉这些行、只按其余的行重新预检。'), '(c2): 未过期时问题行说明推荐可用的下载与剔行');
          assert(sb.document.body.querySelectorAll('.wb-reason').some(n => n.textContent === '存在未通过检查的行，请修正后重新预检。'), '(c2): 真实 Button 渲染确认按钮可见 reason');
          advanceClock(40);
          await sb.turns(4);
          assert.equal(btn('下载问题清单').disabled, true, '(c2): 到期后禁用下载问题清单');
          assert.equal(btn('剔除报错行后重新预检').disabled, true, '(c2): 到期后禁用剔除报错行后重新预检');
          assert(Boolean(btn('重新预检')) && !btn('重新预检').disabled, '(c2): 到期后重新预检保持可用');
          assert(shows('当前预检结果已过期，请点「重新预检」重新核对。'), '(c2): 到期后问题行说明只提示可点的重新预检');
          assert(!shows('可以下载问题清单') && !shows('也可以去掉这些行'), '(c2): 到期后问题行说明不推荐禁用的下载问题清单或剔行');
          assert.equal(
            sb.document.body.querySelectorAll('.wb-reason').filter(n => n.textContent === '预检结果已过期，请重新预检。').length,
            2,
            '(c2): 到期且重新预检可用时问题行两个按钮旁渲染真实 .wb-reason'
          );
          let resolveRecheck = null;
          queue.push(() => new Promise(res => { resolveRecheck = res; }));
          sb.click(btn('重新预检')); await sb.turns(2);
          assert.equal(btn('重新预检').disabled, true, '(c2): 重检在途禁用重新预检');
          assert.equal(btn('下载问题清单').disabled, true, '(c2): 重检在途禁用下载问题清单');
          assert.equal(btn('剔除报错行后重新预检').disabled, true, '(c2): 重检在途禁用剔除报错行');
          assert.equal(btn('确认导入').disabled, true, '(c2): 重检在途禁用确认导入');
          assert.equal(sb.document.body.querySelectorAll('.wb-reason').length, 0, '(c2): 重检在途所有按钮不挂可见 .wb-reason');
          assert(!shows('请重新预检') && !shows('请修正后重新预检') && !shows('请点「重新预检」'), '(c2): 重检在途整页可见文本不出现请重新预检或请修正后重新预检');
          resolveRecheck(imported(tok('f'), [row(3, [], true)], 30));
          await sb.turns(4);
          assert(sb.document.body.querySelectorAll('.wb-reason').some(n => n.textContent === '请先核对并勾选确认项。'), '(c2): 需勾选时确认按钮旁渲染可见 reason');
          advanceClock(40);
          await sb.turns(4);
          let resolveAckRecheck = null;
          queue.push(() => new Promise(res => { resolveAckRecheck = res; }));
          sb.click(btn('重新预检')); await sb.turns(2);
          assert.equal(sb.document.body.querySelectorAll('.wb-reason').length, 0, '(c2): 需勾选预检到期重检在途也不挂可见 .wb-reason');
          assert(!shows('请重新预检') && !shows('请先核对并勾选确认项'), '(c2): 需勾选预检重检在途整页不出现请重新预检或请先核对并勾选确认项');
          resolveAckRecheck(imported(tok('g'), [row(3)], 60000));
          await sb.turns(4);
          hostExpired.unmount();
        }

        // (d) 首次剔行断连后点「下载模板」，模板请求尚在途时保留源自然到期，用户更换新文件并完成新预检，随后旧模板请求失败/超时：
        // 模板下载在途期间不推荐禁用的「更换文件」；旧模板 AbortSignal 已被 abort、新文件预检与「确认导入」无旧下载错误污染。
        {
          const host = openSupplier();
          pick(xlsx('旧文件模板.xlsx'));
          queue.push(imported(tok('7'), [row(2, ['错']), row(3)], 30));
          sb.click(btn('开始预检')); await sb.turns(4);
          queue.push(netDropped());
          sb.click(btn('剔除报错行后重新预检')); await sb.turns(4);
          assert(!btn('确认导入') && Boolean(btn('下载模板')) && !btn('下载模板').disabled, '(d): 首次剔行断连后可点下载模板');

          let rejectOldTemplate = null;
          downloadQueue.push(() => () => new Promise((_res, rej) => { rejectOldTemplate = rej; }));
          sb.click(btn('下载模板')); await sb.turns(2);
          assert.equal(downloads.length, 1);
          assert.equal(downloads[0].signal.aborted, false, '(d): 模板下载正在途');
          assert.equal(btn('更换文件').disabled, true, '(d): 保留源模板下载在途禁用更换文件');
          assert.equal(btn('重新预检').disabled, true, '(d): 保留源模板下载在途禁用重新预检');
          assert(!nonButtonText().includes('更换文件') && !shows('点「重新预检」'), '(d): 保留源模板下载在途不推荐禁用的更换文件或重新预检');

          advanceClock(40);
          await sb.turns(4);
          assert.equal(downloads[0].signal.aborted, true, '(d): 保留源自然到期时必须中止并清空在途模板下载控制器');
          assert(Boolean(btn('更换文件')) && !btn('更换文件').disabled, '(d): 到期复位下载态后立即可点更换文件');

          // 来源结束后再点「下载模板」，在途期间来源摘要同样不得推荐禁用的「更换文件」。
          let resolveEndedTemplate = null;
          downloadQueue.push(() => () => new Promise(res => { resolveEndedTemplate = res; }));
          sb.click(btn('下载模板')); await sb.turns(2);
          assert.equal(btn('更换文件').disabled, true, '(d): 来源结束后模板下载在途禁用更换文件');
          assert(shows('当前保留的预检来源已结束') && !nonButtonText().includes('更换文件'), '(d): 来源结束后模板下载在途不推荐禁用的更换文件');
          resolveEndedTemplate({ filename: '供应商导入模板.xlsx', contentType: 'application/xlsx', blob: {} });
          await sb.turns(4);
          assert(shows('当前保留的预检来源已结束，请点「更换文件」重新选择文件'), '(d): 模板下载结束后恢复推荐可用的更换文件');

          sb.click(btn('更换文件')); await sb.turns(2);
          pick(xlsx('新文件.xlsx'));
          queue.push(imported(tok('8'), [row(3)], 600000));
          sb.click(btn('开始预检')); await sb.turns(4);
          assert(Boolean(btn('确认导入')) && !btn('确认导入').disabled, '(d): 新文件完成预检并可确认导入');

          rejectOldTemplate(failure('模板下载超时', { status: 504, code: 'timeout' }));
          await sb.turns(4);
          assert(!shows('模板下载超时'), '(d): 旧模板下载晚到失败绝不能污染新文件会话');
          assert(Boolean(btn('确认导入')) && !btn('确认导入').disabled, '(d): 旧模板失败不影响新文件预检与确认导入');
          host.unmount();
        }

        // (e) 未决确认下的完整一致性：下载模板受 editLocked 锁定且页脚恒为「取消」；在途重检不推荐任何禁用按钮且不含“尚未写入数据”；
        // 未决且在途未跨期 500 只指引「重试核对上次结果」与「重新预检」；在途跨期 500 保留本次重检未完成与完整诊断信息且不谎称没有重新预检。
        {
          commands.length = 0; downloads.length = 0;
          const host = openSupplier();
          downloadQueue.push(() => async () => ({ filename: '供应商导入模板.xlsx', contentType: 'application/xlsx', blob: {} }));
          sb.click(btn('下载模板')); await sb.turns(4);
          assert.equal(downloads.length, 1);
          assert(Boolean(btn('完成')), '(e): 普通态下载模板成功后页脚变为完成');

          pick(xlsx('未决500.xlsx'));
          queue.push(imported(tok('9'), [row(2, ['错']), row(3)], 60000));
          sb.click(btn('开始预检')); await sb.turns(4);
          queue.push(imported(tok('a'), [row(3)], 30));
          sb.click(btn('剔除报错行后重新预检')); await sb.turns(4);
          cmdQueue.push(failure('结果未知', { status: 503, code: 'service_unavailable' }));
          sb.click(btn('确认导入')); await sb.turns(4);

          // 进入未决后页脚必须回到「取消」，且即便未撤票前或撤票后均不允许发起模板下载。
          assert(Boolean(btn('取消')) && !btn('完成'), '(e): 未决期间页脚关闭按钮恒为取消');
          let rejectInflight = null;
          queue.push(() => new Promise((_r, rej) => { rejectInflight = rej; }));
          sb.click(btn('重新预检')); await sb.turns(2);
          assert(shows('正在重新预检，上次提交结果仍待确认…'), '(e): 未决在途重检提示说明上次提交仍待确认');
          assert(!shows('尚未写入数据'), '(e): 未决在途重检绝不能声称尚未写入数据');
          assert.equal(btn('重试核对上次结果').disabled, true, '(e): 重检在途时真实 Feedback 禁用重放按钮');
          assert(!shows('点「重试核对上次结果」') && !shows('或原确认按钮') && !shows('点「重新预检」'), '(e): 首次重检在途不推荐任何禁用按钮');

          // 先测试未跨期 500：无 data 保留源横幅指引「重试核对上次结果」和「重新预检」，且模板按钮禁用。
          const refFirst500 = 'a5'.repeat(16);
          rejectInflight(failure('服务暂不可用', { status: 500, code: 'service_unavailable', requestRef: refFirst500 }));
          await sb.turns(4);
          assert(shows('本次重新预检没有完成；上次提交结果尚未确认，请点「重试核对上次结果」或点「取消」放弃。'), '(e): 未决 500 展示中性文案');
          assertDiag(
            findAlert(refFirst500),
            { '错误编号': 'service_unavailable', '状态码': '500', '结果编号': refFirst500 },
            '(e): 未决未过期 500 精确保留三项诊断'
          );
          assert(shows('已剔除第 2 行，共 1 行。可先点「重试核对上次结果」核对上次提交，也可点「重新预检」按保留内容重新核对。'), '(e): 未决未过期保留源横幅只指引可用动作');
          assert(!shows('请点「更换文件」') && !shows('要找回请点「更换文件」') && !shows('数据没有改动') && !shows('或原确认按钮'), '(e): 未决未过期 500 不含禁用按钮或未改动文案');
          assert.equal(btn('下载模板').disabled, true, '(e): 未决态下禁用下载模板');
          sb.click(btn('下载模板')); await sb.turns(2);
          assert.equal(downloads.length, 1, '(e): 未决态下 downloadTemplate 处理器按 editLocked 拦停不发新下载');
          assert.equal(btn('更换文件').disabled, true, '(e): 未决态下禁用更换文件');
          assert(Boolean(btn('取消')) && !btn('完成'), '(e): 撤下预检后页脚仍恒为取消');
          assert(Boolean(btn('重试核对上次结果')) && !btn('重试核对上次结果').disabled, '(e): 未决未过期 500 后可点重放');
          assert(Boolean(btn('重新预检')) && !btn('重新预检').disabled, '(e): 未决未过期 500 后仍可点重新预检');

          // 再发一次重检：先核对第二次重检在途期间（无 data 保留源横幅仍在）不推荐任何禁用按钮且清掉旧错，再跨期返回带诊断信息的 500。
          let rejectCross = null;
          queue.push(() => new Promise((_r, rej) => { rejectCross = rej; }));
          sb.click(btn('重新预检')); await sb.turns(2);
          assert.equal(btn('重试核对上次结果').disabled, true, '(e): 第二次重检在途时重放按钮禁用');
          assert.equal(btn('重新预检').disabled, true, '(e): 第二次重检在途时重新预检按钮禁用');
          assert(Boolean(btn('取消')) && !btn('取消').disabled, '(e): 第二次重检在途时取消按钮可用');
          assert(!shows('本次重新预检没有完成'), '(e): 第二次重检在途时已清掉上一次重检失败错误');
          assert(
            !shows('点「重试核对上次结果」') && !shows('点「重新预检」') && !shows('或原确认按钮'),
            '(e): 第二次重检在途时页面不推荐此时已禁用的重放、重新预检或原确认按钮'
          );
          advanceClock(40);
          await sb.turns(4);
          const refUnconfCross500 = 'a6'.repeat(16);
          rejectCross(failure('服务暂不可用', { status: 500, code: 'service_unavailable', requestRef: refUnconfCross500 }));
          await sb.turns(4);
          assert(!shows('没有重新预检'), '(e): 已发出的跨期 500 绝不能声称没有重新预检');
          assert(shows('本次重新预检没有完成；上次提交结果尚未确认，请点「重试核对上次结果」或点「取消」放弃。'), '(e): 未决跨期 500 展示本次重检未完成文案');
          assertDiag(
            findAlert(refUnconfCross500),
            { '错误编号': 'service_unavailable', '状态码': '500', '结果编号': refUnconfCross500 },
            '(e): 未决跨期 500 精确保留错误编号、状态码与结果编号'
          );
          assert(!shows('操作未完成，请核对后重试。'), '(e): 未决跨期 500 映射文案不降级');
          assert(shows('已剔除第 2 行，共 1 行。当前保留的预检来源已过期；请点「重试核对上次结果」核对上次提交，或点「取消」放弃。'), '(e): 未决跨期 500 保留源横幅只指引重放与取消');
          assert(!shows('点「重新预检」') && !shows('请点「更换文件」') && !shows('要找回请点「更换文件」') && !shows('数据没有改动') && !shows('或原确认按钮'), '(e): 未决跨期 500 不推荐任何禁用或已撤按钮');
          assert.equal(btn('重新预检').disabled, true, '(e): 跨期后停用重新预检');
          assert.equal(btn('更换文件').disabled, true, '(e): 未决跨期仍禁用更换文件');
          assert.equal(btn('下载模板').disabled, true, '(e): 未决跨期仍禁用下载模板');
          assert(Boolean(btn('重试核对上次结果')) && !btn('重试核对上次结果').disabled, '(e): 未决跨期 500 后重放按钮真实可用');
          assert(Boolean(btn('取消')) && !btn('取消').disabled, '(e): 未决跨期 500 后取消按钮真实可用');

          cmdQueue.push({ ok: true, result: 'committed', receipt_ref: tok('z'), data: { summary: { updated: 1 } } });
          sb.click(btn('重试核对上次结果')); await sb.turns(4);
          assert.equal(commands.length, 2);
          assert.equal(commands[1].request_key, commands[0].request_key, '(e): 未决跨期 500 后仍按原键重放成功');
          assert(Boolean(btn('完成')), '(e): 重放成功完成');
          host.unmount();

          // (f) 未剔行的本机文件（!sourceEnded）在未决态重传返回 422：不误报剔行剩零行，走通用未决文案且点名按钮均可用。
          const hostLocal = openSupplier();
          pick(xlsx('本机未决422.xlsx'));
          queue.push(imported(tok('b'), [row(3)], 60000));
          sb.click(btn('开始预检')); await sb.turns(4);
          cmdQueue.push(failure('结果未知', { status: 503, code: 'service_unavailable' }));
          sb.click(btn('确认导入')); await sb.turns(4);
          queue.push(failure('表头缺失，数据没有改动。', { status: 422, code: 'invalid_input', confirmedUncommitted: true }));
          sb.click(btn('重新预检')); await sb.turns(4);
          assert(shows('本次重新预检没有完成；上次提交结果尚未确认，请点「重试核对上次结果」或点「取消」放弃。'), '(f): 未剔行本机 422 走通用未决文案');
          assert(!shows('没有可保留的有效行') && !shows('数据没有改动'), '(f): 未剔行本机 422 不误报剔行剩零行也不声称数据未改动');
          assert(Boolean(btn('重试核对上次结果')) && !btn('重试核对上次结果').disabled, '(f): 重放按钮可用');
          assert(Boolean(btn('取消')) && !btn('取消').disabled, '(f): 取消按钮可用');
          hostLocal.unmount();
        }

        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True


def test_flow2_r7_inflight_confirm_409_busy_feedback_and_bulk_unconfirmed():
    """R7 封板回归：首发确认在途跨期 409 保留三项诊断；普通 409 的下载模板/重检双忙态收起重新预检指令；本机校验失败后下载模板四控件禁用并收起格式指令；批删未决重检断连走中性未决文案。"""
    report = _run_node(
        _SANDBOX_PREAMBLE
        + _FLOW2_SANDBOX
        + r"""

        // (a) A1-1 内存宿主：首发确认在途跨期（即便定时器未跳帧）收到 409 终拒 → 立即结束来源并精确保留三项诊断与换文件指引。
        {
          const host = openSupplier();
          pick(xlsx('首发在途跨期.xlsx'));
          queue.push(imported(tok('1'), [row(2, ['错']), row(3)], 60000));
          sb.click(btn('开始预检')); await sb.turns(4);
          queue.push(imported(tok('2'), [row(3)], 30));
          sb.click(btn('剔除报错行后重新预检')); await sb.turns(4);
          let rejectConfirm = null;
          cmdQueue.push(() => new Promise((_res, rej) => { rejectConfirm = rej; }));
          sb.click(btn('确认导入')); await sb.turns(2);
          moveClockWithoutTimers(40);
          const refInflight409 = 'b2'.repeat(16);
          rejectConfirm(failure('预检结果已过期，数据没有改动。请点「重新预检」重新核对。', {
            status: 409, code: 'stale_write', requestRef: refInflight409, confirmedUncommitted: true
          }));
          await sb.turns(4);
          assert(!btn('确认导入') && !btn('重新预检') && !btn('开始预检'), '(a): 首发确认在途跨期 409 立即结束来源');
          assert(Boolean(btn('更换文件')) && !btn('更换文件').disabled, '(a): 来源结束后更换文件可用');
          const alertInflight = findAlert(refInflight409);
          assertDiag(
            alertInflight,
            { '错误编号': 'stale_write', '状态码': '409', '结果编号': refInflight409 },
            '(a): 首发确认在途跨期 409 精确保留三项诊断'
          );
          assert(alertInflight.textContent.includes('预检结果已过期，数据没有改动。请点「更换文件」重新选择文件后预检。'), '(a): 错误框指引更换文件');
          assert(!shows('保留的内容已失效') && !shows('请点「重新预检」'), '(a): 不被本地到期覆写也不出现已撤重新预检指引');
          host.unmount();
        }

        // (b) A1-2 普通 409 的两个忙态：有效保留源确认收到 409 后，「下载模板」在途与「重新预检」在途期间均禁用重新预检、收起重新预检指令并精确保留三项诊断。
        {
          const host = openSupplier();
          pick(xlsx('普通409双忙态.xlsx'));
          queue.push(imported(tok('3'), [row(2, ['错']), row(3)], 60000));
          sb.click(btn('开始预检')); await sb.turns(4);
          queue.push(imported(tok('4'), [row(3)], 60000));
          sb.click(btn('剔除报错行后重新预检')); await sb.turns(4);
          const refBusy409 = 'b3'.repeat(16);
          const server409Msg = '预检之后资料已变化，请点「重新预检」重新核对。';
          cmdQueue.push(failure(server409Msg, {
            status: 409, code: 'stale_write', requestRef: refBusy409, confirmedUncommitted: true
          }));
          sb.click(btn('确认导入')); await sb.turns(4);
          assert(shows(server409Msg), '(b): 空闲态显示服务端原始 409 文案');
          assertDiag(
            findAlert(refBusy409),
            { '错误编号': 'stale_write', '状态码': '409', '结果编号': refBusy409 },
            '(b): 空闲态精确保留三项诊断'
          );

          // 忙态 1：下载模板在途
          let resolveBusyTmpl = null;
          downloadQueue.push(() => () => new Promise(res => { resolveBusyTmpl = res; }));
          sb.click(btn('下载模板')); await sb.turns(2);
          assert.equal(btn('重新预检').disabled, true, '(b): 下载模板在途禁用重新预检');
          const alertDuringTmpl = findAlert(refBusy409);
          assertDiag(
            alertDuringTmpl,
            { '错误编号': 'stale_write', '状态码': '409', '结果编号': refBusy409 },
            '(b): 下载模板在途精确保留三项诊断'
          );
          assert(alertDuringTmpl.textContent.includes('本次确认未提交，数据没有改动。'), '(b): 下载模板在途显示中性未提交文案');
          assert(!shows('请点「重新预检」') && !shows('操作未完成，请核对后重试。'), '(b): 下载模板在途不含请点重新预检且不降级');
          resolveBusyTmpl({ filename: '供应商导入模板.xlsx', contentType: 'application/xlsx', blob: {} });
          await sb.turns(4);
          assert.equal(btn('重新预检').disabled, false, '(b): 下载模板完成后恢复重新预检可用');
          assert(shows(server409Msg), '(b): 下载模板完成后恢复原服务端 409 文案');

          // 忙态 2：重新预检在途
          let resolveBusyRecheck = null;
          queue.push(() => new Promise(res => { resolveBusyRecheck = res; }));
          sb.click(btn('重新预检')); await sb.turns(2);
          assert.equal(btn('重新预检').disabled, true, '(b): 重新预检在途禁用重新预检');
          const alertDuringRecheck = findAlert(refBusy409);
          assertDiag(
            alertDuringRecheck,
            { '错误编号': 'stale_write', '状态码': '409', '结果编号': refBusy409 },
            '(b): 重新预检在途精确保留三项诊断'
          );
          assert(alertDuringRecheck.textContent.includes('本次确认未提交，数据没有改动。'), '(b): 重新预检在途显示中性未提交文案');
          assert(!shows('请点「重新预检」') && !shows('操作未完成，请核对后重试。'), '(b): 重新预检在途不含请点重新预检且不降级');
          resolveBusyRecheck(imported(tok('5'), [row(3)], 60000));
          await sb.turns(4);
          assert(Boolean(btn('确认导入')) && !btn('确认导入').disabled, '(b): 重新预检完成后恢复可确认');
          host.unmount();
        }

        // (c) 非法后缀 .txt 在选文件准入阶段当场报错拦截且不污染既有来源；本机文件内容校验失败后下载模板在途：
        //     四控件全禁用、收起校验错误指令，下载完成后恢复原校验错误文案且重新预检与更换文件仍在场。
        {
          const host = openSupplier();
          pick({ name: '错误格式.txt', size: 16, slice: () => ({ arrayBuffer: async () => new Uint8Array([1, 2, 3, 4]).buffer }) });
          assert(shows('请选择 CSV 或 XLSX 文件。'), '(c): 非法后缀在 acceptFiles 阶段当场报错拦截');
          assert(!btn('更换文件') && shows('选择 CSV / XLSX 文件'), '(c): 非法后缀不污染进入已选文件态');

          // 选入扩展名为 .xlsx 但文件头非 PK 魔数的文件触发本机内容校验失败；再选 .txt 同样当场拦截且不清空既有来源。
          pick({ name: '伪装工作簿.xlsx', size: 16, slice: () => ({ arrayBuffer: async () => new Uint8Array([1, 2, 3, 4]).buffer }) });
          assert(shows('伪装工作簿.xlsx') && Boolean(btn('更换文件')), '(c): 合规后缀文件进入已选待预检态');
          pick({ name: '二次错误.txt', size: 16, slice: () => ({ arrayBuffer: async () => new Uint8Array([1, 2, 3, 4]).buffer }) });
          assert(shows('请选择 CSV 或 XLSX 文件。') && shows('伪装工作簿.xlsx'), '(c): 既有有效来源下选入非法后缀不清空既有来源');

          sb.click(btn('开始预检')); await sb.turns(4);
          assert(shows('文件内容不是 XLSX 工作簿，请勿只修改扩展名。'), '(c): 假后缀 XLSX 预检报本机内容校验错误');
          assert(Boolean(btn('重新预检')) && Boolean(btn('更换文件')), '(c): 本机校验失败后展示重新预检与更换文件');

          let resolveFormatTmpl = null;
          downloadQueue.push(() => () => new Promise(res => { resolveFormatTmpl = res; }));
          sb.click(btn('下载模板')); await sb.turns(2);
          const fileInput = sb.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'file');
          assert.equal(fileInput.disabled, true, '(c): 下载模板在途禁用文件输入');
          assert.equal(btn('Excel (.xlsx)').disabled, true, '(c): 下载模板在途禁用 Excel 格式按钮');
          assert.equal(btn('CSV (.csv)').disabled, true, '(c): 下载模板在途禁用 CSV 格式按钮');
          assert.equal(btn('更换文件').disabled, true, '(c): 下载模板在途禁用更换文件');
          assert.equal(btn('重新预检').disabled, true, '(c): 下载模板在途禁用重新预检');
          assert(shows('本次文件预检没有得到可用结果。'), '(c): 下载模板在途显示中性预检失败句');
          assert(!shows('文件内容不是 XLSX 工作簿') && !shows('操作未完成，请核对后重试。'), '(c): 下载模板在途不含校验错误指令且不降级');

          resolveFormatTmpl({ filename: '供应商导入模板.xlsx', contentType: 'application/xlsx', blob: {} });
          await sb.turns(4);
          assert(shows('文件内容不是 XLSX 工作簿，请勿只修改扩展名。'), '(c): 下载模板完成后恢复原校验错误文案');
          assert(Boolean(btn('重新预检')) && !btn('重新预检').disabled, '(c): 下载模板完成后重新预检仍在场且可用');
          assert(Boolean(btn('更换文件')) && !btn('更换文件').disabled, '(c): 下载模板完成后更换文件仍在场且可用');
          host.unmount();
        }

        // (d) 批删（mode: 'bulk'）首次确认断连进入未决后点「重新预检」再次断连：走未决中性文案，整页绝不出现“刷新页面核对最新状态”。
        {
          const host = openSupplierBulk();
          queue.push(bulkPreview(tok('6'), 60000));
          sb.click(btn('开始预检')); await sb.turns(4);
          sb.change(ack(), '', true);
          cmdQueue.push(failure('这次提交结果尚未确认，请勿刷新页面，直接点「重试核对上次结果」或原确认按钮按原编号核对；若本机服务未响应，请确认软件仍在运行后再试。'));
          sb.click(btn('确认删除')); await sb.turns(4);
          assert(Boolean(btn('重试核对上次结果')) && !btn('重试核对上次结果').disabled, '(d): 批删首次确认断连进入未决态');
          queue.push(netDropped());
          sb.click(btn('重新预检')); await sb.turns(4);
          assert.equal(bulkPreviews.length, 2, '(d): 批删首检与未决重检各发 1 次 bulk-preview');
          assert(!shows('刷新页面核对最新状态'), '(d): 批删未决重检断连整页不出现刷新页面指令');
          assert(shows('本次重新预检没有完成；上次提交结果尚未确认，请点「重试核对上次结果」或点「取消」放弃。'), '(d): 批删未决重检断连展示未决中性文案');
          assert(Boolean(btn('重试核对上次结果')) && !btn('重试核对上次结果').disabled, '(d): 批删未决重检断连后重放按钮可用');
          assert(Boolean(btn('取消')) && !btn('取消').disabled, '(d): 批删未决重检断连后取消按钮可用');
          cmdQueue.push({ ok: true, result: 'committed', receipt_ref: tok('d'), data: { deleted_count: 1 } });
          sb.click(btn('重试核对上次结果')); await sb.turns(4);
          assert(shows('已删除 1 条。'), '(d): 批量删除不经写后读结算，按原键重放确收即出完成行');
          host.unmount();
        }

        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True
