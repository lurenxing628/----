import TrialAdoptionHistoryAPI from './TrialAdoptionHistoryAPI.js';
import WorkbenchNavigation from './WorkbenchNavigation.js';

const KEY = 'trialAdoptionHistory';

function sanitize(saved, scenarioRef) {
  if (!saved || typeof saved !== 'object' || saved.scenario_ref !== scenarioRef) return null;
  return TrialAdoptionHistoryAPI.states.includes(saved.status) ? saved.status : null;
}

function restore(scenarioRef) {
  const saved = WorkbenchNavigation.readAuxiliary(KEY);
  return sanitize(saved, scenarioRef) || 'all';
}

// 仅轻量记忆采用状态筛选；写入 history.state 异常时静默留在按条目 owner 隔离的内存缓存，绝不向界面弹报错框。
function remember(scenarioRef, status) {
  WorkbenchNavigation.writeAuxiliary(KEY, { status, scenario_ref: scenarioRef });
}

const TrialAdoptionHistoryState = {
  restore,
  remember,
};
export { TrialAdoptionHistoryState, restore, remember };
export default TrialAdoptionHistoryState;
