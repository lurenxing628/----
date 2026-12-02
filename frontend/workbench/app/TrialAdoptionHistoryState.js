import C from './TrialContract.js';
import TrialAdoptionHistoryAPI from './TrialAdoptionHistoryAPI.js';
import { ref48, token32 } from './shared/contract/kit.js';

const KEY = 'trialAdoptionHistory';
const defaults = () => ({ tab: 'delivery', status: 'all', page: 1, size: 20 });
function restore(scenarioRef) {
  const saved = history.state && history.state[KEY];
  if (!saved || saved.scenario_ref !== scenarioRef) return defaults();
  C.check(['delivery', 'capacity', 'preparation', 'history', 'adoptions', 'issues', 'tasks', 'unplanned'].includes(saved.tab)
    && TrialAdoptionHistoryAPI.states.includes(saved.status) && Number.isSafeInteger(saved.page) && saved.page > 0
    && [10, 20, 50].includes(saved.size) && (!saved.snapshot_ref || token32(saved.snapshot_ref)),
  '采用记录的查看状态恢复不了，请点「刷新采用记录」。');
  return saved;
}
function remember(scenarioRef, patch) {
  if (!ref48(scenarioRef)) return;
  let base;
  try { base = restore(scenarioRef); } catch (_) { base = defaults(); }
  const saved = { ...base, ...patch, scenario_ref: scenarioRef };
  history.replaceState({ ...history.state, [KEY]: saved }, '', location.href);
}
// 本页确收这个方案的采用后，存下的查看状态按「刷新采用记录」的规则重来：丢弃旧读票、回到第一页，筛选、每页条数和页签照旧。
// 没存过这个方案的查看状态，就没有旧票可丢。
function restart(scenarioRef) {
  const saved = history.state && history.state[KEY];
  if (saved && saved.scenario_ref === scenarioRef) history.replaceState({ ...history.state, [KEY]: { ...saved, page: 1, snapshot_ref: null } }, '', location.href);
}
function openPlan(scenarioRef, planRef, navigate) {
  C.check(ref48(scenarioRef) && ref48(planRef));
  const entry = history.state && history.state.workbench;
  C.check(entry && entry.view === 'trial' && entry.context && entry.context.scenario_ref === scenarioRef,
    '无法打开正式计划，请刷新后重试。');
  return navigate('gantt', { plan_ref: planRef });
}
const TrialAdoptionHistoryState = { restore, remember, restart, openPlan };
export { TrialAdoptionHistoryState, restore, remember, restart, openPlan };
export default TrialAdoptionHistoryState;
