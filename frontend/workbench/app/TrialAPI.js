import T from './shared/network/transport.js';
import { commandReceipt } from './shared/contract/kit.js';

const ROOT = '/api/workbench/v1', BASE = ROOT + '/trial';
const INVALID = '试调数据不完整或不一致，请刷新后重试。';

function read(path, q, signal) {
  return T.read(ROOT + path, q, { signal, timeout: 60000 });
}
// 新增试调的预检与提交发同一份内容：原来源与显示范围（必传，没有范围时是 {}）。
const createInput = (base, scope) => ({ base, scope });
// 创建预检是一次性结果，不绑数据版本（meta.snapshot_ref 为空）；创建时由写令牌核对预检时的数据。
async function preview(base, scope, signal) {
  return T.preview(BASE + '/drafts/preview', createInput(base, scope), { signal, timeout: 60000 });
}
async function command(intent, token, requestKey) {
  const suffix = intent.action === 'create' ? '/drafts' : '/drafts/' + intent.draft_ref + '/' + intent.action;
  return commandReceipt(await T.command(BASE + suffix, {
    request_key: requestKey,
    write_token: token,
    input: intent.input
  }, { timeout: 60000 }), ['committed', 'unchanged'], INVALID);
}
const TrialAPI = { read, createInput, preview, command };
export { TrialAPI, read, createInput, preview, command };
export default TrialAPI;
