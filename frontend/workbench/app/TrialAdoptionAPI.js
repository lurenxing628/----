import T from './shared/network/transport.js';
import { checker, commandReceipt } from './shared/contract/kit.js';

const BASE = '/api/workbench/v1/trial/scenarios/';
const INVALID = '读到的采用数据不完整或对不上，这次没有确认采用。请刷新重试。';
const check = checker(INVALID);

function sameScenario(a, b) {
  return a.scenario_ref === b.scenario_ref && a.draft_ref === b.draft_ref
    && a.scenario_task_count === b.scenario_task_count
    && a.baseline.plan_ref === b.baseline.plan_ref && a.baseline.version === b.baseline.version;
}
function source(data) {
  return {
    scenario_ref: data.scenario_ref, draft_ref: data.draft_ref, baseline: data.baseline,
    task_count: data.task_count, scenario_task_count: data.scenario_task_count
  };
}
function previewResult(v, original) {
  const d = v.data;
  if (d.validation.can_adopt === true) {
    check(sameScenario(d, original));
  }
  return d;
}
async function preview(original, signal) {
  return previewResult(await T.preview(BASE + original.scenario_ref + '/adopt-preview', {}, { signal, timeout: 30000 }), original);
}
async function adopt(previewData, writeToken, values, requestKey) {
  return commandReceipt(await T.command(BASE + previewData.scenario_ref + '/adopt', {
    write_token: writeToken,
    request_key: requestKey,
    input: values
  }, { timeout: 30000 }), ['committed'], INVALID);
}
const TrialAdoptionAPI = { preview, adopt, source, sameScenario };
export { TrialAdoptionAPI, preview, adopt, source, sameScenario };
export default TrialAdoptionAPI;
