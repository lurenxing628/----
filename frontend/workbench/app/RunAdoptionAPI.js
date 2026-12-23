import T from './shared/network/transport.js';
import { ref48, checker, commandReceipt, failure } from './shared/contract/kit.js';

const BASE = '/api/workbench/v1/';
const INVALID = '读到的采用数据不完整，请刷新重试。';
const check = checker(INVALID);

// 三类正式采用（排产候选、试调方案、定额校准）只在确认时才收的两项填写，也是后端 422 字段错误的路径。
const INPUT_FIELDS = ['reason', 'declared_operator'];
const OPERATOR_MISSING = '请填写经办人。';
// 三类正式采用共用的经办人/原因纯准入：返回 { values, fields } 供直接确认或扩展字段（如一步采用方案名）汇总校验复用。
function admitInput(v) {
  const reason = v.reason.trim(),
    declared_operator = v.declared_operator.trim();
  if (!declared_operator) return { values: null, fields: [{ path: 'declared_operator', message: OPERATOR_MISSING }] };
  return { values: reason ? { reason, declared_operator } : { declared_operator }, fields: [] };
}
// 三类正式采用共用的填写准入，也是确认前唯一的本地校验：经办人必填，缺了标在经办人输入框下；原因选填，
// 不填就不带这一项，由后端记下本领域的缺省说明。字数等值域由后端按原文码点校验，422 带字段路径。
function input(v) {
  const { values, fields } = admitInput(v);
  if (fields.length) throw failure(fields[0].message, { fields });
  return values;
}
// 结果里显示这次提交的采用原因；没填时后端已记下缺省说明，界面只说明没填，不在前端另抄一份说明文字。
const reasonText = (values) => (values.reason === undefined ? '未填写，系统已自动记录采用说明' : values.reason);
// 三类正式采用共用：确认被拒后，这份已发布的采用预检还能不能再确认。结果未知不撤，留给原键重放；
// 明确未提交时，只有窗内可改正字段的错误能凭同一份预检重发，其余拒绝都撤下预检。
function invalidatesAdoptionPreview(error, editableFields = INPUT_FIELDS) {
  return (
    error.confirmedUncommitted &&
    !(error.fields.length > 0 && error.fields.every((row) => editableFields.includes(row.path)))
  );
}
const candidatePath = (candidateRef) => BASE + 'scheduling/candidates/' + candidateRef;
async function preview(candidateRef, signal) {
  check(ref48(candidateRef));
  return (await T.preview(candidatePath(candidateRef) + '/adopt-preview', {}, { signal, timeout: 30000 })).data;
}
async function adopt(previewData, writeToken, values, requestKey) {
  return commandReceipt(
    await T.command(
      candidatePath(previewData.candidate_ref) + '/adopt',
      {
        write_token: writeToken,
        request_key: requestKey,
        input: values,
      },
      { timeout: 30000 },
    ),
    ['committed'],
    INVALID,
  );
}
const RunAdoptionAPI = { INPUT_FIELDS, preview, adopt, admitInput, input, reasonText, invalidatesAdoptionPreview };
export { RunAdoptionAPI, INPUT_FIELDS, preview, adopt, admitInput, input, reasonText, invalidatesAdoptionPreview };
export default RunAdoptionAPI;
