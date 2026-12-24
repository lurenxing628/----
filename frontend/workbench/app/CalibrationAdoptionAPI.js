import T from './shared/network/transport.js';
import C from './CalibrationAPI.js';
import { equal, failure, commandReceipt } from './shared/contract/kit.js';

const BASE = '/api/workbench/v1/calibration/';
const INVALID = '读到的采用结果不完整，请刷新后核对。';

// 经办人与选填的采用原因只在确认时随采用请求送出（填写准入见 RunAdoptionAPI.input）；预检不收填写，改填写不让预检过期。
const binding = (row) => Object.fromEntries(C.bindingFields.map((k) => [k, row[k]]));

// 预检回包里的建议行与发起预检时的绑定事实不一致，说明模板、原定额或完工记录已被别处改过：
// 按已有的过期码 calibration_source_changed 报出，发布式预检据此撤下这份预检。
function previewResult(value, original) {
  const d = value.data;
  if (!equal(binding(d.suggestion), original))
    throw failure('模板、原定额或完工记录已变化，请点「刷新所选模板」后重新预检。', {
      code: 'calibration_source_changed',
    });
  return d;
}

async function preview(row, signal) {
  const original = binding(row);
  return previewResult(
    await T.preview(BASE + original.template_operation_ref + '/adopt-preview', {}, { signal, timeout: 30000 }),
    original,
  );
}

async function adopt(previewData, writeToken, values, requestKey) {
  return commandReceipt(
    await T.command(
      BASE + previewData.suggestion.template_operation_ref + '/adopt',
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

const CalibrationAdoptionAPI = { preview, adopt, binding };

export { CalibrationAdoptionAPI, preview, adopt, binding };
export default CalibrationAdoptionAPI;
