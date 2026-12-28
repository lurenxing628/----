import T from './shared/network/transport.js';
import { commandReceipt } from './shared/contract/kit.js';

const ROOT = '/api/workbench/v1',
  BASE = ROOT + '/trial';
const INVALID = '试调数据不完整或不一致，请刷新后重试。';

function read(path, q, signal) {
  return T.read(ROOT + path, q, { signal, timeout: 60000 });
}
function scenarioAdoption(scenarioRef, signal) {
  return read('/trial/scenarios/' + encodeURIComponent(scenarioRef) + '/adoption', undefined, signal);
}
// 新增试调预检与提交分离：预检收来源与显示范围（必传，没有范围时是 {}），提交只带 preview_ref 与可选草稿名称。
const previewConfirmInput = (previewRef, name = '') => {
  const trimmed = typeof name === 'string' ? name.trim() : '';
  return trimmed ? { preview_ref: previewRef, name: trimmed } : { preview_ref: previewRef };
};
// 创建预检是一次性结果，创建时凭 preview_ref 核对预检时的数据。
async function preview(base, scope, signal) {
  return T.preview(BASE + '/drafts/preview', { base, scope }, { signal, timeout: 60000 });
}
async function refreshPreview(draftRef, signal) {
  return T.preview(BASE + '/drafts/' + draftRef + '/refresh-preview', {}, { signal, timeout: 60000 });
}
async function command(intent, requestKey) {
  const suffix = intent.action === 'create' ? '/drafts' : '/drafts/' + intent.draft_ref + '/' + intent.action;
  return commandReceipt(
    await T.command(
      BASE + suffix,
      {
        request_key: requestKey,
        input: intent.input,
      },
      { timeout: 60000 },
    ),
    ['committed', 'unchanged'],
    INVALID,
  );
}
const TrialAPI = { read, scenarioAdoption, previewConfirmInput, preview, refreshPreview, command };
export { TrialAPI, read, scenarioAdoption, previewConfirmInput, preview, refreshPreview, command };
export default TrialAPI;
