import T from './shared/network/transport.js';
import C from './CalibrationAPI.js';
import { equal, failure, commandReceipt } from './shared/contract/kit.js';

const BASE = '/api/workbench/v1/calibration/';
const INVALID = '读到的采用结果不完整，没有确认采用。';

// 校准采用在预检和确认时都收的两项填写，也是后端 422 字段错误的路径；表单就地认领这两项的错误，总错误框不再重复。
const INPUT_FIELDS = ['reason', 'declared_operator'];
const MISSING = { reason: '请填写采用原因。', declared_operator: '请填写经办人。' };

// 采用表单的唯一校验点：原因和经办人两项必填，校验后去掉首尾空白；字数等值域由后端校验，422 带字段路径。
// 两项必填的本地错误与后端同一套路径，标在对应输入框上。
function input(draft) {
  INPUT_FIELDS.forEach(path => {
    const message = MISSING[path];
    if (!draft[path].trim()) throw failure(message, { fields: [{ path, message }] });
  });
  return { reason: draft.reason.trim(), declared_operator: draft.declared_operator.trim() };
}

const confirmation = filled => ({ ...filled, confirm: true });
const binding = row => Object.fromEntries(C.bindingFields.map(k => [k, row[k]]));

// 预检回包里的建议行与发起预检时的绑定事实不一致，说明模板、原定额或完工记录已被别处改过：
// 按已有的过期码 calibration_source_changed 报出，发布式预检据此撤下这份预检与勾选。
function previewResult(value, original) {
  const d = value.data;
  if (!equal(binding(d.suggestion), original))
    throw failure('模板、原定额或完工记录已变化，请点「刷新所选模板」后重新预检。', { code: 'calibration_source_changed' });
  return d;
}

async function preview(row, filled, signal) {
  const original = binding(row);
  return previewResult(await T.preview(BASE + original.template_operation_ref + '/adopt-preview', { input: filled }, { signal, timeout: 30000 }), original);
}

async function adopt(previewData, writeToken, requestKey) {
  const templateRef = previewData.suggestion.template_operation_ref;
  const confirmedInput = confirmation(previewData.input);
  return commandReceipt(await T.command(BASE + templateRef + '/adopt', {
    write_token: writeToken,
    request_key: requestKey,
    input: confirmedInput
  }, { timeout: 30000 }), ['committed'], INVALID);
}

const CalibrationAdoptionAPI = { INPUT_FIELDS, preview, adopt, binding, input };

export { CalibrationAdoptionAPI, INPUT_FIELDS, preview, adopt, binding, input };
export default CalibrationAdoptionAPI;
