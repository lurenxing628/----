import T from './shared/network/transport.js';
import RunAdoptionAPI from './RunAdoptionAPI.js';
import { checker, commandReceipt, failure } from './shared/contract/kit.js';

const BASE = '/api/workbench/v1/trial/scenarios/';
const DRAFT_BASE = '/api/workbench/v1/trial/drafts/';
const INVALID = '读到的采用数据不完整或对不上，这次没有确认采用。请刷新重试。';
const check = checker(INVALID);
const SAVE_AND_ADOPT_FIELDS = ['name', ...RunAdoptionAPI.INPUT_FIELDS];
const NAME_MISSING = '请填写试调方案名称。';

function sameScenario(a, b) {
  return (
    a.scenario_ref === b.scenario_ref &&
    a.draft_ref === b.draft_ref &&
    a.scenario_task_count === b.scenario_task_count &&
    a.baseline.plan_ref === b.baseline.plan_ref &&
    a.baseline.version === b.baseline.version
  );
}
function sameDraft(original, preview) {
  if (original.draft_ref !== preview.draft_ref || original.revision !== preview.draft_revision) return false;
  if (preview.validation.can_adopt === true) {
    return (
      original.baseline.plan_ref === preview.baseline.plan_ref && original.baseline.version === preview.baseline.version
    );
  }
  return preview.validation.can_adopt === false;
}
function source(data) {
  return {
    scenario_ref: data.scenario_ref,
    draft_ref: data.draft_ref,
    baseline: data.baseline,
    task_count: data.task_count,
    scenario_task_count: data.scenario_task_count,
  };
}
function draftSource(data) {
  return { draft_ref: data.draft_ref, revision: data.revision, baseline: data.baseline, task_count: data.task_count };
}
function saveAndAdoptInput(v) {
  const name = v.name.trim();
  const base = RunAdoptionAPI.admitInput(v);
  const fields = name ? base.fields : [{ path: 'name', message: NAME_MISSING }, ...base.fields];
  if (fields.length) throw failure(fields[0].message, { fields });
  return { name, ...base.values };
}
function previewResult(v, original) {
  const d = v.data;
  if (d.validation.can_adopt === true) {
    check(sameScenario(d, original));
  }
  return d;
}
async function preview(original, signal) {
  return previewResult(
    await T.preview(BASE + original.scenario_ref + '/adopt-preview', {}, { signal, timeout: 30000 }),
    original,
  );
}
async function adopt(previewData, values, requestKey) {
  return commandReceipt(
    await T.command(
      BASE + previewData.scenario_ref + '/adopt',
      {
        request_key: requestKey,
        input: { preview_ref: previewData.preview_ref, ...values },
      },
      { timeout: 30000 },
    ),
    ['committed'],
    INVALID,
  );
}
async function previewSaveAndAdopt(original, signal) {
  const v = await T.preview(
    DRAFT_BASE + original.draft_ref + '/save-and-adopt-preview',
    { expected_revision: original.revision },
    { signal, timeout: 30000 },
  );
  const out = v.data;
  check(sameDraft(original, out));
  return out;
}
async function saveAndAdopt(previewData, values, requestKey) {
  return commandReceipt(
    await T.command(
      DRAFT_BASE + previewData.draft_ref + '/save-and-adopt',
      {
        request_key: requestKey,
        input: { preview_ref: previewData.preview_ref, ...values },
      },
      { timeout: 30000 },
    ),
    ['committed'],
    INVALID,
  );
}
const TrialAdoptionAPI = {
  SAVE_AND_ADOPT_FIELDS,
  preview,
  adopt,
  source,
  sameScenario,
  previewSaveAndAdopt,
  saveAndAdopt,
  draftSource,
  sameDraft,
  saveAndAdoptInput,
};
export {
  TrialAdoptionAPI,
  SAVE_AND_ADOPT_FIELDS,
  preview,
  adopt,
  source,
  sameScenario,
  previewSaveAndAdopt,
  saveAndAdopt,
  draftSource,
  sameDraft,
  saveAndAdoptInput,
};
export default TrialAdoptionAPI;
