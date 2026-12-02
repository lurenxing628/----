import T from './shared/network/transport.js';
import { ref48, checker, commandReceipt } from './shared/contract/kit.js';

const BASE = '/api/workbench/v1/';
const INVALID = '读到的采用数据不完整，请刷新重试。';
const check = checker(INVALID);

// 候选采用与试调采用在确认时才收的两项填写，也是后端 422 字段错误的路径。
const INPUT_FIELDS = ['reason', 'declared_operator'];
// 候选采用与试调采用共用的填写准入：只管两项必填；字数等值域由后端按原文码点校验，422 带字段路径。
function input(v) {
  check(INPUT_FIELDS.every(name => v[name].trim()), '请填写采用原因和经办人。');
  return { confirm: true, reason: v.reason.trim(), declared_operator: v.declared_operator.trim() };
}
// 候选采用与试调采用共用：确认被拒后，这份已发布的采用预检还能不能再确认。结果未知不撤，留给原键重放；
// 明确未提交时，只有原因、经办人的字段错误能在窗内改正后凭同一份预检重发，其余拒绝都撤下预检。
function invalidatesAdoptionPreview(error) {
  return error.confirmedUncommitted && !(error.fields.length > 0 && error.fields.every(row => INPUT_FIELDS.includes(row.path)));
}
const candidatePath = candidateRef => BASE + 'scheduling/candidates/' + candidateRef;
async function preview(candidateRef, signal) {
  check(ref48(candidateRef));
  return (await T.preview(candidatePath(candidateRef) + '/adopt-preview', {}, { signal, timeout: 30000 })).data;
}
async function adopt(previewData, writeToken, values, requestKey) {
  return commandReceipt(await T.command(candidatePath(previewData.candidate_ref) + '/adopt', {
    write_token: writeToken,
    request_key: requestKey,
    input: values
  }, { timeout: 30000 }), ['committed'], INVALID);
}
const RunAdoptionAPI = { INPUT_FIELDS, preview, adopt, input, invalidatesAdoptionPreview };
export { RunAdoptionAPI, INPUT_FIELDS, preview, adopt, input, invalidatesAdoptionPreview };
export default RunAdoptionAPI;
